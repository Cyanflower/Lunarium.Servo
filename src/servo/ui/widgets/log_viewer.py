"""Streaming log viewer with ultra-slim flat filter bar, 100ms batching, and border-subtitle status."""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from datetime import tzinfo

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Input, RichLog, Static

from servo.core import ActionTask, ServiceManager
from servo.models import (
    CompiledLogFilter,
    ControllerCapability,
    LogClientFilter,
    LogEntry,
    LogLevel,
    LogQuery,
    LogTimeRange,
    ServiceRef,
)
from servo.ui.formatters import format_log_entry, format_plain_log_entry
from servo.ui.widgets.chip import ActionChip

_LEVEL_CYCLE = (LogLevel.UNKNOWN, LogLevel.INFO, LogLevel.WARN, LogLevel.ERROR)
_LEVEL_LABELS = {
    LogLevel.UNKNOWN: "ALL",
    LogLevel.INFO: "INF+",
    LogLevel.WARN: "WRN+",
    LogLevel.ERROR: "ERR+",
}


class LogViewerPane(Vertical):
    """High-throughput streaming log widget with backend query controls and instant client filter."""

    class ReadyMatched(Message):
        def __init__(self, ref: ServiceRef, task: ActionTask) -> None:
            super().__init__()
            self.ref = ref
            self.task = task

    class StatusChanged(Message):
        def __init__(self, subtitle: str) -> None:
            super().__init__()
            self.subtitle = subtitle

    def __init__(self, manager: ServiceManager, tz: tzinfo) -> None:
        super().__init__(id="view-logs")
        self._manager = manager
        self._tz = tz
        self._ref: ServiceRef | None = None
        self._invocation_id: str | None = None
        self._allow_current_run: bool = True
        self._allow_follow: bool = True

        self._time_range: LogTimeRange = LogTimeRange.CURRENT_RUN
        self._follow: bool = True
        self._paused: bool = False
        self._client_filter = LogClientFilter()
        self._compiled_filter: CompiledLogFilter = self._client_filter.compile()

        max_lines = manager.config.ui.log_buffer_lines
        self._buffer: deque[LogEntry] = deque(maxlen=max_lines)
        self._pending: list[LogEntry] = []
        self._paused_dropped_count: int = 0
        self._stream_task: asyncio.Task[None] | None = None
        self._stream_gen: int = 0
        self._stream_error: str = ""
        self._matched_count: int = 0
        self._last_subtitle: str = ""

    def compose(self) -> ComposeResult:
        with Horizontal(id="log-toolbar"):
            yield Input(placeholder="/ 搜索日志…", id="log-search-input")
            yield Input(placeholder="- 排除…", id="log-exclude-input")
            yield ActionChip(".*", "toggle:regex", id="chip-regex")
            yield ActionChip("ALL", "cycle:level", id="chip-level")
            yield ActionChip("本次启动", "cycle:range", id="chip-range")
            yield ActionChip("● Live", "toggle:follow", classes="-live", id="chip-follow")
            yield ActionChip("▶", "toggle:pause", id="chip-pause")
        err_banner = Static("", id="log-error-banner")
        err_banner.display = False
        yield err_banner
        yield RichLog(
            id="log-output",
            highlight=False,
            markup=False,
            wrap=True,
            auto_scroll=True,
            max_lines=self._manager.config.ui.log_buffer_lines,
        )

    def on_mount(self) -> None:
        self.set_interval(0.1, self._flush_pending)

    async def on_unmount(self) -> None:
        await self.stop_stream()

    def focus_search(self) -> None:
        self.query_one("#log-search-input", Input).focus()

    def focus_log(self) -> None:
        self.query_one("#log-output", RichLog).focus()

    async def set_service(
        self,
        ref: ServiceRef | None,
        *,
        invocation_id: str | None = None,
        force_reload: bool = False,
    ) -> None:
        if not force_reload and ref == self._ref:
            if (
                invocation_id
                and invocation_id != self._invocation_id
                and self._time_range is LogTimeRange.CURRENT_RUN
            ):
                self._invocation_id = invocation_id
                await self._restart_stream()
            return

        self._ref = ref
        self._invocation_id = invocation_id
        self._stream_error = ""

        if ref is not None:
            ctrl = self._manager.get_controller(ref.controller_id)
            caps = ctrl.capabilities
            self._allow_current_run = ControllerCapability.CURRENT_RUN_LOGS in caps
            self._allow_follow = ControllerCapability.FOLLOW_LOGS in caps
            if not self._allow_current_run and self._time_range is LogTimeRange.CURRENT_RUN:
                self._time_range = LogTimeRange.HOUR_1
            if not self._allow_follow:
                self._follow = False
        self._sync_toolbar_chips()
        await self._restart_stream()

    async def stop_stream(self) -> None:
        if self._stream_task is not None:
            self._stream_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._stream_task
            self._stream_task = None

    async def _restart_stream(self) -> None:
        self._stream_gen += 1
        gen = self._stream_gen
        await self.stop_stream()
        self._buffer.clear()
        self._pending.clear()
        self._paused_dropped_count = 0
        self._matched_count = 0
        self._stream_error = ""

        log_widget = self.query_one("#log-output", RichLog)
        log_widget.clear()

        if self._ref is None:
            self._publish_status()
            return

        ref = self._ref
        query = LogQuery(
            lines=self._manager.config.ui.log_initial_lines,
            time_range=self._time_range,
            invocation_id=self._invocation_id,
        )
        follow = self._follow and self._allow_follow

        async def _consume() -> None:
            try:
                if follow:
                    async for entry in self._manager.stream_logs(ref, query):
                        if gen != self._stream_gen:
                            return
                        self._ingest_entry(ref, entry)
                else:
                    entries = await self._manager.fetch_logs(ref, query)
                    for entry in entries:
                        if gen != self._stream_gen:
                            return
                        self._ingest_entry(ref, entry)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if gen == self._stream_gen:
                    self._stream_error = f"日志读取失败: {exc}"
                    self._publish_status()

        self._stream_task = asyncio.create_task(_consume(), name=f"servo-logs:{ref.key}")
        self._publish_status()

    def _ingest_entry(self, ref: ServiceRef, entry: LogEntry) -> None:
        self._buffer.append(entry)
        matched_task = self._manager.tasks.observe_log_entry(ref, entry)
        if matched_task is not None:
            self.post_message(self.ReadyMatched(ref, matched_task))

        if self._paused:
            if self._compiled_filter.matches(entry):
                self._paused_dropped_count += 1
            return

        self._pending.append(entry)

    def _flush_pending(self) -> None:
        if not self._pending:
            if self._paused and self._paused_dropped_count > 0:
                self._publish_status()
            return

        batch = self._pending
        self._pending = []
        log_widget = self.query_one("#log-output", RichLog)
        log_widget.auto_scroll = not self._paused

        for entry in batch:
            if self._compiled_filter.matches(entry):
                log_widget.write(format_log_entry(entry, self._tz))
                self._matched_count += 1

        self._publish_status()

    def _rerender_from_buffer(self) -> None:
        self._pending.clear()
        self._paused_dropped_count = 0
        self._matched_count = 0
        log_widget = self.query_one("#log-output", RichLog)
        log_widget.clear()
        log_widget.auto_scroll = not self._paused

        for entry in self._buffer:
            if self._compiled_filter.matches(entry):
                log_widget.write(format_log_entry(entry, self._tz))
                self._matched_count += 1
        self._publish_status()

    def _recompile_filter(self) -> None:
        self._compiled_filter = self._client_filter.compile()
        invalid = self._compiled_filter.regex_error is not None
        self.query_one("#log-search-input", Input).set_class(
            invalid and bool(self._client_filter.search), "-invalid"
        )
        self.query_one("#log-exclude-input", Input).set_class(
            invalid and bool(self._client_filter.exclude), "-invalid"
        )
        self._rerender_from_buffer()

    def _sync_toolbar_chips(self) -> None:
        chip_regex = self.query_one("#chip-regex", ActionChip)
        chip_regex.set_class(self._client_filter.use_regex, "-active")

        chip_level = self.query_one("#chip-level", ActionChip)
        chip_level.update(_LEVEL_LABELS[self._client_filter.min_level])
        chip_level.set_class(self._client_filter.min_level > LogLevel.UNKNOWN, "-active")

        chip_range = self.query_one("#chip-range", ActionChip)
        chip_range.update(self._time_range.display_label)

        chip_follow = self.query_one("#chip-follow", ActionChip)
        chip_follow.set_disabled(not self._allow_follow)
        chip_follow.update("● Live" if self._follow else "○ Static")
        chip_follow.set_class(self._follow and self._allow_follow, "-live")

        chip_pause = self.query_one("#chip-pause", ActionChip)
        chip_pause.update("⏸" if self._paused else "▶")
        chip_pause.set_class(self._paused, "-warn")

    def _publish_status(self) -> None:
        err_banner = self.query_one("#log-error-banner", Static)
        err_msg = self._stream_error or (
            f"正则错误: {self._compiled_filter.regex_error}"
            if self._compiled_filter.regex_error
            else ""
        )
        if err_msg:
            err_banner.update(f"⚠ {err_msg}")
            err_banner.display = True
        else:
            err_banner.display = False

        if self._ref is None:
            subtitle = ""
        else:
            parts = [
                f"{self._matched_count}/{len(self._buffer)}",
                self._time_range.display_label,
                self._manager.config.ui.timezone,
            ]
            if self._paused:
                parts.append(f"⏸ 暂停 (+{self._paused_dropped_count})")
            elif self._follow and self._allow_follow:
                parts.append("● 实时流")
            subtitle = " · ".join(parts)

        if subtitle != self._last_subtitle:
            self._last_subtitle = subtitle
            self.post_message(self.StatusChanged(subtitle))

    @property
    def current_subtitle(self) -> str:
        return self._last_subtitle

    # Public interactive actions
    def toggle_regex(self) -> None:
        self._client_filter.use_regex = not self._client_filter.use_regex
        self._sync_toolbar_chips()
        self._recompile_filter()

    def cycle_level(self) -> None:
        idx = _LEVEL_CYCLE.index(self._client_filter.min_level)
        self._client_filter.min_level = _LEVEL_CYCLE[(idx + 1) % len(_LEVEL_CYCLE)]
        self._sync_toolbar_chips()
        self._recompile_filter()

    async def cycle_time_range(self) -> None:
        self._time_range = self._time_range.cycle(allow_current_run=self._allow_current_run)
        self._sync_toolbar_chips()
        await self._restart_stream()

    async def toggle_follow(self) -> None:
        if not self._allow_follow:
            return
        self._follow = not self._follow
        self._sync_toolbar_chips()
        await self._restart_stream()

    def toggle_pause(self) -> None:
        self._paused = not self._paused
        self._sync_toolbar_chips()
        if not self._paused:
            self._rerender_from_buffer()
        else:
            self.query_one("#log-output", RichLog).auto_scroll = False
            self._publish_status()

    def get_filtered_plain_text(self) -> str:
        lines = [
            format_plain_log_entry(entry, self._tz)
            for entry in self._buffer
            if self._compiled_filter.matches(entry)
        ]
        return "\n".join(lines)

    # Textual widget event handlers
    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "log-search-input":
            self._client_filter.search = event.value
            self._recompile_filter()
        elif event.input.id == "log-exclude-input":
            self._client_filter.exclude = event.value
            self._recompile_filter()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id in {"log-search-input", "log-exclude-input"}:
            self.focus_log()

    async def on_action_chip_pressed(self, event: ActionChip.Pressed) -> None:
        cid = event.chip_id
        if cid == "toggle:regex":
            self.toggle_regex()
        elif cid == "cycle:level":
            self.cycle_level()
        elif cid == "cycle:range":
            await self.cycle_time_range()
        elif cid == "toggle:follow":
            await self.toggle_follow()
        elif cid == "toggle:pause":
            self.toggle_pause()
