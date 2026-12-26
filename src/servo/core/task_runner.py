"""Asynchronous long-running action tracker with locks, smart timeouts, and ready detection."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

from servo.core.audit import AuditLogger
from servo.core.config import ServiceOverlayConfig
from servo.interfaces import ServiceController
from servo.models import ActionDef, ActionResult, LogEntry, ServiceRef, ServiceSummary
from servo.parsers import strip_ansi


class TaskState(StrEnum):
    """Execution lifecycle state for an interactive action task."""

    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(slots=True)
class ActionTask:
    """Tracks a single asynchronous action executed against a service or controller."""

    target_key: str
    controller_id: str
    ref: ServiceRef | None
    action: ActionDef
    timeout_sec: float
    old_pid: int | None = None
    started_mono: float = field(default_factory=time.monotonic)
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    finished_mono: float | None = None
    state: TaskState = TaskState.RUNNING
    result: ActionResult | None = None
    ready_regex: re.Pattern[str] | None = None
    ready_matched: bool = False
    ready_line: str = ""
    watch_ready_until_mono: float | None = None

    @property
    def is_running(self) -> bool:
        return self.state is TaskState.RUNNING

    @property
    def elapsed_sec(self) -> float:
        end = self.finished_mono if self.finished_mono is not None else time.monotonic()
        return max(0.0, end - self.started_mono)


class TaskAlreadyRunningError(RuntimeError):
    """Raised when an action is requested for a target with an in-flight action."""


class TaskRunner:
    """Runs slow control actions without blocking UI and monitors post-restart readiness."""

    def __init__(
        self,
        audit: AuditLogger,
        *,
        on_task_finished: Callable[[ActionTask], Awaitable[None] | None] | None = None,
        ready_grace_sec: float = 45.0,
    ) -> None:
        self._audit = audit
        self._on_task_finished = on_task_finished
        self._ready_grace_sec = ready_grace_sec
        self._tasks: dict[str, ActionTask] = {}
        self._bg_handles: dict[str, asyncio.Task[ActionTask]] = {}

    @staticmethod
    def target_key(controller_id: str, ref: ServiceRef | None) -> str:
        return ref.key if ref is not None else f"{controller_id}:__controller__"

    @staticmethod
    def compute_timeout(
        summary: ServiceSummary | None,
        overlay: ServiceOverlayConfig | None,
    ) -> float:
        if overlay is not None and overlay.action_timeout_sec is not None:
            return overlay.action_timeout_sec
        if summary is not None and summary.stop_timeout_sec is not None:
            return max(60.0, summary.stop_timeout_sec + 30.0)
        return 120.0

    def get_task(self, controller_id: str, ref: ServiceRef | None = None) -> ActionTask | None:
        return self._tasks.get(self.target_key(controller_id, ref))

    def active_tasks(self) -> list[ActionTask]:
        return [task for task in self._tasks.values() if task.is_running]

    def start_action(
        self,
        controller: ServiceController,
        action: ActionDef,
        *,
        ref: ServiceRef | None = None,
        summary: ServiceSummary | None = None,
        overlay: ServiceOverlayConfig | None = None,
    ) -> ActionTask:
        key = self.target_key(controller.id, ref)
        existing = self._tasks.get(key)
        if existing is not None and existing.is_running:
            raise TaskAlreadyRunningError(
                f"{key} 正在执行 {existing.action.label}（已耗时 {existing.elapsed_sec:.0f}s）"
            )

        timeout_sec = self.compute_timeout(summary, overlay)
        ready_regex: re.Pattern[str] | None = None
        if (
            ref is not None
            and action.id in {"start", "restart", "reload"}
            and overlay is not None
            and overlay.ready_pattern
        ):
            ready_regex = re.compile(overlay.ready_pattern)

        task_record = ActionTask(
            target_key=key,
            controller_id=controller.id,
            ref=ref,
            action=action,
            timeout_sec=timeout_sec,
            old_pid=summary.pid if summary is not None else None,
            ready_regex=ready_regex,
        )
        self._tasks[key] = task_record

        async def _runner() -> ActionTask:
            t0 = time.monotonic()
            try:
                result = await controller.execute_action(
                    action.id,
                    ref.name if ref is not None else None,
                    timeout_sec=timeout_sec,
                )
                if result.duration_sec <= 0:
                    result.duration_sec = time.monotonic() - t0
                task_record.result = result
                task_record.state = TaskState.SUCCEEDED if result.ok else TaskState.FAILED
                if result.ok and task_record.ready_regex is not None:
                    task_record.watch_ready_until_mono = time.monotonic() + self._ready_grace_sec
            except asyncio.CancelledError:
                task_record.state = TaskState.CANCELLED
                task_record.result = ActionResult(
                    ok=False,
                    message="任务已取消",
                    exit_code=-1,
                    duration_sec=time.monotonic() - t0,
                )
                raise
            except Exception as exc:
                task_record.state = TaskState.FAILED
                task_record.result = ActionResult(
                    ok=False,
                    message=f"执行异常: {exc}",
                    exit_code=-1,
                    duration_sec=time.monotonic() - t0,
                )
            finally:
                task_record.finished_mono = time.monotonic()
                if task_record.result is not None:
                    self._audit.record(
                        controller_id=controller.id,
                        service=ref.name if ref is not None else None,
                        action_id=action.id,
                        result=task_record.result,
                    )
                self._bg_handles.pop(key, None)
                if self._on_task_finished is not None:
                    maybe = self._on_task_finished(task_record)
                    if asyncio.iscoroutine(maybe):
                        await maybe
            return task_record

        self._bg_handles[key] = asyncio.create_task(_runner(), name=f"servo-action:{key}")
        return task_record

    def observe_log_entry(self, ref: ServiceRef, entry: LogEntry) -> ActionTask | None:
        """Return the task if an incoming live log line matches its ready_pattern."""
        task_record = self._tasks.get(ref.key)
        if (
            task_record is None
            or task_record.ready_regex is None
            or task_record.ready_matched
        ):
            return None

        now = time.monotonic()
        if not task_record.is_running and (
            task_record.watch_ready_until_mono is None or now > task_record.watch_ready_until_mono
        ):
            return None

        # Ignore historical lines emitted before the action was triggered
        if entry.timestamp is not None and entry.timestamp < task_record.started_at:
            return None

        clean = strip_ansi(entry.message)
        if task_record.ready_regex.search(clean):
            task_record.ready_matched = True
            task_record.ready_line = clean.strip()
            return task_record
        return None

    async def wait(self, controller_id: str, ref: ServiceRef | None = None) -> ActionTask | None:
        key = self.target_key(controller_id, ref)
        handle = self._bg_handles.get(key)
        if handle is None:
            return self._tasks.get(key)
        return await handle

    async def cancel_all(self) -> None:
        handles = list(self._bg_handles.values())
        for handle in handles:
            handle.cancel()
        if handles:
            await asyncio.gather(*handles, return_exceptions=True)
        self._bg_handles.clear()
