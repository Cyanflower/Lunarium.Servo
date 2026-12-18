"""Multi-controller ServiceManager coordinating discovery, overlays, safety, and logs."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

from servo.core.audit import AuditLogger
from servo.core.config import ProtectionLevel, ServiceOverlayConfig, ServoConfig
from servo.core.health import CrashLoopDetector, CrashLoopInfo
from servo.core.safety import SafetyDecision, SafetyGuard
from servo.core.task_runner import ActionTask, TaskRunner
from servo.interfaces import LogParser, ProbeResult, ServiceController
from servo.models import (
    ActionDef,
    ActionScope,
    ConfigDocument,
    LogEntry,
    LogQuery,
    ServiceDetail,
    ServiceRef,
    ServiceSummary,
)
from servo.parsers import LogParserRegistry


@dataclass(slots=True)
class ManagedService:
    """UI-facing view model combining live controller state with config overlays and health."""

    summary: ServiceSummary
    controller_display_name: str
    controller_read_only: bool
    overlay: ServiceOverlayConfig | None = None
    crash_loop: CrashLoopInfo = CrashLoopInfo()
    active_task: ActionTask | None = None

    @property
    def ref(self) -> ServiceRef:
        return self.summary.ref

    @property
    def display_name(self) -> str:
        if self.overlay is not None and self.overlay.alias:
            return self.overlay.alias
        return self.summary.ref.name

    @property
    def group(self) -> str:
        if self.overlay is not None and self.overlay.group:
            return self.overlay.group
        return self.controller_display_name

    @property
    def protection(self) -> ProtectionLevel:
        if self.overlay is not None:
            return self.overlay.protection
        return ProtectionLevel.NORMAL


class ServiceManager:
    """UI-independent application facade coordinating controllers and core services."""

    def __init__(
        self,
        config: ServoConfig,
        controllers: list[ServiceController],
        *,
        on_task_finished: Callable[[ActionTask], Awaitable[None] | None] | None = None,
    ) -> None:
        self.config = config
        self._controllers: dict[str, ServiceController] = {c.id: c for c in controllers}
        self._controller_order: list[str] = [c.id for c in controllers]
        self._probe_results: dict[str, ProbeResult] = {}
        self._latest_services: dict[ServiceRef, ManagedService] = {}

        self.parsers = LogParserRegistry()
        for parser_cfg in config.log_parsers.values():
            if parser_cfg.type == "regex":
                self.parsers.register_regex(
                    parser_cfg.name,
                    parser_cfg.pattern,
                    level_map=parser_cfg.level_map,
                )

        self.safety = SafetyGuard()
        self.health = CrashLoopDetector()
        self.audit = AuditLogger(config.audit_path)
        self.tasks = TaskRunner(self.audit, on_task_finished=on_task_finished)

    @property
    def controllers(self) -> list[ServiceController]:
        return [self._controllers[cid] for cid in self._controller_order]

    def get_controller(self, controller_id: str) -> ServiceController:
        return self._controllers[controller_id]

    @property
    def probe_results(self) -> dict[str, ProbeResult]:
        return dict(self._probe_results)

    async def initialize(self) -> dict[str, ProbeResult]:
        async def _probe_one(ctrl: ServiceController) -> tuple[str, ProbeResult]:
            try:
                res = await ctrl.probe()
            except Exception as exc:
                res = ProbeResult(available=False, detail=str(exc))
            return ctrl.id, res

        pairs = await asyncio.gather(*(_probe_one(c) for c in self.controllers))
        self._probe_results = dict(pairs)
        return self.probe_results

    async def refresh_services(
        self,
        *,
        controller_id: str | None = None,
        include_all: bool = False,
    ) -> tuple[list[ManagedService], list[str]]:
        """Refresh services from all available (or selected) controllers."""
        targets = (
            [self._controllers[controller_id]]
            if controller_id and controller_id in self._controllers
            else self.controllers
        )
        errors: list[str] = []

        async def _fetch_one(ctrl: ServiceController) -> list[ManagedService]:
            probe = self._probe_results.get(ctrl.id)
            if probe is not None and not probe.available:
                return []
            try:
                summaries = await ctrl.list_services(include_all=include_all)
            except Exception as exc:
                errors.append(f"[{ctrl.display_name}] 刷新失败: {exc}")
                return []

            managed: list[ManagedService] = []
            for summary in summaries:
                overlay = self.config.get_service_overlay(summary.ref)
                crash_info = self.health.observe(summary)
                running = self.tasks.get_task(ctrl.id, summary.ref)
                managed.append(
                    ManagedService(
                        summary=summary,
                        controller_display_name=ctrl.display_name,
                        controller_read_only=ctrl.read_only,
                        overlay=overlay,
                        crash_loop=crash_info,
                        active_task=running if running and running.is_running else None,
                    )
                )
            return managed

        nested = await asyncio.gather(*(_fetch_one(ctrl) for ctrl in targets))
        items: list[ManagedService] = [item for group in nested for item in group]

        # Deterministic sort: group -> display_name -> raw name
        items.sort(key=lambda m: (m.group.lower(), m.display_name.lower(), m.ref.name.lower()))
        self._latest_services = {item.ref: item for item in items}
        return items, errors

    def get_cached_service(self, ref: ServiceRef) -> ManagedService | None:
        return self._latest_services.get(ref)

    async def get_detail(self, ref: ServiceRef) -> ServiceDetail:
        ctrl = self.get_controller(ref.controller_id)
        return await ctrl.get_detail(ref.name)

    async def get_config(self, ref: ServiceRef) -> ConfigDocument | None:
        ctrl = self.get_controller(ref.controller_id)
        return await ctrl.get_config(ref.name)

    def get_parser(self, ref: ServiceRef) -> LogParser:
        overlay = self.config.get_service_overlay(ref)
        return self.parsers.get(overlay.log_parser if overlay is not None else None)

    def parse_log(self, ref: ServiceRef, entry: LogEntry) -> LogEntry:
        return self.get_parser(ref).parse(entry)

    async def fetch_logs(self, ref: ServiceRef, query: LogQuery) -> list[LogEntry]:
        ctrl = self.get_controller(ref.controller_id)
        parser = self.get_parser(ref)
        entries = await ctrl.fetch_logs(ref.name, query)
        return [parser.parse(entry) for entry in entries]

    async def stream_logs(self, ref: ServiceRef, query: LogQuery) -> AsyncIterator[LogEntry]:
        ctrl = self.get_controller(ref.controller_id)
        parser = self.get_parser(ref)
        async for entry in ctrl.stream_logs(ref.name, query):
            yield parser.parse(entry)

    def evaluate_action(
        self,
        controller_id: str,
        action: ActionDef,
        ref: ServiceRef | None = None,
    ) -> SafetyDecision:
        ctrl = self.get_controller(controller_id)
        overlay = self.config.get_service_overlay(ref) if ref is not None else None
        return self.safety.evaluate(
            action,
            controller_read_only=ctrl.read_only,
            service_name=ref.name if ref is not None else None,
            overlay=overlay,
        )

    def list_service_actions(self, ref: ServiceRef) -> list[tuple[ActionDef, SafetyDecision]]:
        ctrl = self.get_controller(ref.controller_id)
        cached = self._latest_services.get(ref)
        summary = cached.summary if cached is not None else None
        actions = [a for a in ctrl.get_actions(summary) if a.scope is ActionScope.SERVICE]
        return [(a, self.evaluate_action(ctrl.id, a, ref)) for a in actions]

    def list_controller_actions(
        self,
        controller_id: str | None = None,
    ) -> list[tuple[ServiceController, ActionDef, SafetyDecision]]:
        targets = (
            [self._controllers[controller_id]]
            if controller_id and controller_id in self._controllers
            else self.controllers
        )
        result: list[tuple[ServiceController, ActionDef, SafetyDecision]] = []
        for ctrl in targets:
            probe = self._probe_results.get(ctrl.id)
            if probe is not None and not probe.available:
                continue
            for action in ctrl.get_actions(None):
                if action.scope is ActionScope.CONTROLLER:
                    decision = self.evaluate_action(ctrl.id, action, None)
                    result.append((ctrl, action, decision))
        return result

    def start_action(
        self,
        controller_id: str,
        action: ActionDef,
        *,
        ref: ServiceRef | None = None,
    ) -> ActionTask:
        ctrl = self.get_controller(controller_id)
        cached = self._latest_services.get(ref) if ref is not None else None
        overlay = self.config.get_service_overlay(ref) if ref is not None else None
        return self.tasks.start_action(
            ctrl,
            action,
            ref=ref,
            summary=cached.summary if cached is not None else None,
            overlay=overlay,
        )

    async def close(self) -> None:
        await self.tasks.cancel_all()
        await asyncio.gather(*(ctrl.close() for ctrl in self.controllers), return_exceptions=True)
