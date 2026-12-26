"""Style B compact rounded status & quick-control card above the main content card."""

from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Static

from servo.core import ActionTask, ManagedService, ProtectionLevel, SafetyDecision
from servo.models import ActionDef, DangerLevel, ServiceRef
from servo.ui.formatters import format_bytes, format_status_pill, format_uptime
from servo.ui.widgets.chip import ActionChip

_PRIMARY_ACTION_IDS = ("restart", "start", "stop", "reload")
_VIEW_TABS = (
    ("view-logs", "1 Logs"),
    ("view-overview", "2 Info"),
    ("view-config", "3 Config"),
)


class ServiceHeader(Vertical):
    """Compact 2-row rounded card showing vitals, inline actions, and view switcher."""

    class ActionRequested(Message):
        def __init__(self, ref: ServiceRef, action_id: str) -> None:
            super().__init__()
            self.ref = ref
            self.action_id = action_id

    class ViewRequested(Message):
        def __init__(self, view_id: str) -> None:
            super().__init__()
            self.view_id = view_id

    def __init__(self) -> None:
        super().__init__(id="service-card")
        self._service: ManagedService | None = None
        self._action_task: ActionTask | None = None
        self._active_view: str = "view-logs"
        self._last_action_sig: tuple[tuple[str, bool, str], ...] = ()

    def compose(self) -> ComposeResult:
        yield Static("等待选择服务…", id="service-metrics-row")
        task_row = Static("", id="service-task-row")
        task_row.display = False
        yield task_row
        with Horizontal(id="service-controls-row"):
            yield Horizontal(id="service-inline-actions")
            yield Static("", classes="ctrl-spacer")
            for view_id, label in _VIEW_TABS:
                cls = "-active" if view_id == self._active_view else ""
                yield ActionChip(label, f"view:{view_id}", classes=cls, id=f"chip-{view_id}")

    def on_mount(self) -> None:
        self.border_title = "Service"
        self.border_subtitle = ""

    def set_active_view(self, view_id: str) -> None:
        self._active_view = view_id
        for vid, _ in _VIEW_TABS:
            chip = self.query_one(f"#chip-{vid}", ActionChip)
            chip.set_class(vid == view_id, "-active")

    async def update_service(
        self,
        service: ManagedService | None,
        task: ActionTask | None = None,
        actions: list[tuple[ActionDef, SafetyDecision]] | None = None,
    ) -> None:
        self._service = service
        self._action_task = task
        self._refresh_display()
        if actions is not None:
            await self._sync_inline_actions(actions)

    def refresh_task_timer(self) -> None:
        if self._action_task is not None and self._action_task.is_running:
            self._render_task_line()

    def _refresh_display(self) -> None:
        metrics_widget = self.query_one("#service-metrics-row", Static)

        if self._service is None:
            self.border_title = "Service"
            self.border_subtitle = ""
            self.set_class(False, "-busy")
            self.set_class(False, "-alert")
            metrics_widget.update("未发现或未选择服务 · 按 a 切换「关注 / 全部」")
            self._render_task_line()
            return

        svc = self._service
        s = svc.summary

        title = (
            f"{svc.display_name} ({s.ref.name})"
            if svc.display_name != s.ref.name
            else svc.display_name
        )
        self.border_title = title

        sub_parts = [svc.controller_display_name]
        if svc.protection is ProtectionLevel.STRICT:
            sub_parts.append("🔒 STRICT")
        elif svc.protection is ProtectionLevel.READONLY or svc.controller_read_only:
            sub_parts.append("RO")
        self.border_subtitle = " · ".join(sub_parts)

        self.set_class(svc.crash_loop.is_crash_loop, "-alert")

        line = Text()
        line.append_text(
            format_status_pill(
                s.status,
                s.raw_status,
                crash_loop=svc.crash_loop.is_crash_loop,
            )
        )
        line.append("   PID ", style="#767676")
        line.append(str(s.pid or "-"), style="#d0d0d0")
        line.append("   运行 ", style="#767676")
        line.append(format_uptime(s.started_at), style="#d0d0d0")
        line.append("   内存 ", style="#767676")
        line.append(format_bytes(s.memory_bytes), style="#d0d0d0")
        if s.cpu_percent is not None:
            line.append("   CPU ", style="#767676")
            line.append(f"{s.cpu_percent:.1f}%", style="#d0d0d0")
        line.append("   重启 ", style="#767676")
        restarts_style = (
            "bold #ff5f87"
            if svc.crash_loop.is_crash_loop
            else ("#ffd787" if (s.restarts or 0) > 0 else "#d0d0d0")
        )
        line.append("-" if s.restarts is None else str(s.restarts), style=restarts_style)
        if s.enabled is not None:
            line.append("   自启 ", style="#767676")
            line.append("✓" if s.enabled else "✗", style="#5fd7af" if s.enabled else "#767676")
        if svc.crash_loop.is_crash_loop:
            line.append(f"   ⚠ {svc.crash_loop.reason}", style="bold #ff5f87")
        metrics_widget.update(line)
        self._render_task_line()

    def _render_task_line(self) -> None:
        task_widget = self.query_one("#service-task-row", Static)
        task = self._action_task
        busy = task is not None and task.is_running
        self.set_class(busy, "-busy")
        if busy and task is not None:
            task_widget.update(
                f"⏳ 正在执行 {task.action.label}… 已耗时 {task.elapsed_sec:.0f}s "
                f"/ 超时预算 {task.timeout_sec:.0f}s（可自由切看日志与其他服务）"
            )
            task_widget.display = True
        else:
            task_widget.update("")
            task_widget.display = False

    async def _sync_inline_actions(
        self,
        actions: list[tuple[ActionDef, SafetyDecision]],
    ) -> None:
        primary = [pair for pair in actions if pair[0].id in _PRIMARY_ACTION_IDS]
        sig = tuple((a.id, d.allowed, d.danger.value) for a, d in primary)
        if sig == self._last_action_sig:
            return
        self._last_action_sig = sig

        holder = self.query_one("#service-inline-actions", Horizontal)
        await holder.remove_children()
        for action, decision in primary:
            key = f"[{action.shortcut}] " if action.shortcut else ""
            label = Text()
            label.append(key, style="#87afff" if decision.allowed else "#444444")
            label.append(action.label)
            cls = ""
            if decision.danger is DangerLevel.STRICT:
                cls = "-danger"
            elif decision.danger is DangerLevel.CONFIRM:
                cls = "-warn"
            chip = ActionChip(
                label,
                f"act:{action.id}",
                is_disabled=not decision.allowed,
                classes=cls,
            )
            chip.tooltip = decision.reason if not decision.allowed else action.description
            await holder.mount(chip)

    def on_action_chip_pressed(self, event: ActionChip.Pressed) -> None:
        cid = event.chip_id
        if cid.startswith("view:"):
            self.post_message(self.ViewRequested(cid[5:]))
        elif cid.startswith("act:") and self._service is not None:
            self.post_message(self.ActionRequested(self._service.ref, cid[4:]))
