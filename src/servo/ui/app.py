"""Main Textual Application for Lunarium.Servo (transparent rounded-card Style B)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shlex
import subprocess
from datetime import datetime
from pathlib import Path

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Vertical
from textual.events import Resize
from textual.screen import Screen
from textual.widgets import ContentSwitcher, Input

from servo.core import (
    ActionTask,
    ManagedService,
    ServiceManager,
    TaskAlreadyRunningError,
    TaskState,
)
from servo.models import ActionDef, ConfigDocument, DangerLevel, ServiceRef, ServiceStatus
from servo.ui.commands import ServoCommandProvider
from servo.ui.modals import AuditModal, ConfirmActionModal, HelpModal
from servo.ui.widgets import (
    ConfigPane,
    ControllerBar,
    LogViewerPane,
    OverviewPane,
    ServiceHeader,
    ServiceListPane,
    ShortcutBar,
)

_STYLES_DIR = Path(__file__).parent / "styles"

_VIEW_TITLES = {
    "view-logs": "Logs",
    "view-overview": "Overview",
    "view-config": "Config",
}


class ServoApp(App[None]):
    """Responsive dual-pane interactive TUI with transparent background and rounded cards."""

    TITLE = "Lunarium.Servo"
    CSS_PATH = [
        _STYLES_DIR / "layout.tcss",
        _STYLES_DIR / "theme.tcss",
    ]
    COMMANDS = App.COMMANDS | {ServoCommandProvider}

    BINDINGS = [
        Binding("q", "quit", "退出"),
        Binding("j", "cursor_down", "下一项", show=False),
        Binding("k", "cursor_up", "上一项", show=False),
        Binding("1", "tab_logs", "Logs", show=False),
        Binding("2", "tab_overview", "Overview", show=False),
        Binding("3", "tab_config", "Config", show=False),
        Binding("z", "toggle_zen", "全屏"),
        Binding("a", "toggle_focus", "关注/全部"),
        Binding("c", "cycle_controller", "切控制器"),
        Binding("r", "restart_service", "Restart"),
        Binding("s", "start_service", "Start"),
        Binding("x", "stop_service", "Stop"),
        Binding("R", "reload_service", "Reload", show=False),
        Binding("slash", "focus_search", "搜索"),
        Binding("space", "toggle_pause", "暂停日志"),
        Binding("f", "toggle_follow", "Follow"),
        Binding("i", "cycle_log_range", "时间范围"),
        Binding("l", "cycle_log_level", "日志级别"),
        Binding("y", "copy_logs", "复制日志"),
        Binding("E", "export_logs", "导出日志", show=False),
        Binding("A", "show_audit", "审计", show=False),
        Binding("question_mark", "show_help", "帮助"),
    ]

    def __init__(self, manager: ServiceManager) -> None:
        custom_css = manager.config.ui.custom_tcss
        extra_css = [Path(custom_css)] if custom_css and Path(custom_css).exists() else []
        super().__init__(
            css_path=[*self.CSS_PATH, *extra_css],
            ansi_color=manager.config.ui.transparent,
        )

        self.manager = manager
        self._tz = manager.config.ui.resolve_tzinfo()
        self._active_controller_id: str | None = None
        self._focus_only: bool = any(
            c.default_focus_only and bool(c.focus_patterns)
            for c in manager.config.controllers
            if c.enabled
        )
        self._active_view: str = "view-logs"
        self._zen_mode: bool = False
        self._services: list[ManagedService] = []
        self._selected_ref: ServiceRef | None = None
        self._refresh_lock = asyncio.Lock()
        self._shutting_down: bool = False

        # Hook async task completion notifications back into the UI
        self.manager.tasks._on_task_finished = self._on_task_finished

    @property
    def _main_screen(self) -> Screen | None:
        """Return the base application screen even when a ModalScreen is pushed on top."""
        if not self.screen_stack:
            return None
        return self.screen_stack[0]

    @property
    def active_controller_id(self) -> str | None:
        return self._active_controller_id

    @property
    def active_view(self) -> str:
        return self._active_view

    @property
    def selected_service(self) -> ManagedService | None:
        if self._selected_ref is None:
            return None
        return self.manager.get_cached_service(self._selected_ref)

    def compose(self) -> ComposeResult:
        yield ControllerBar(
            self.manager.controllers,
            self.manager.probe_results,
            active_controller=self._active_controller_id,
            focus_only=self._focus_only,
        )
        with Container(id="workspace", classes="layout-wide"):
            yield ServiceListPane()
            with Vertical(id="detail-pane"):
                yield ServiceHeader()
                with (
                    Vertical(id="content-card"),
                    ContentSwitcher(initial="view-logs", id="content-switcher"),
                ):
                    yield LogViewerPane(self.manager, self._tz)
                    yield OverviewPane()
                    yield ConfigPane(allow_edit=self.manager.config.ui.allow_edit_config)
        yield ShortcutBar()

    async def on_mount(self) -> None:
        if self.manager.config.ui.theme:
            with contextlib.suppress(Exception):
                self.theme = self.manager.config.ui.theme

        base = self._main_screen
        if base is not None:
            base.set_class(self.manager.config.ui.transparent, "transparent-bg")
            card = base.query_one("#content-card", Vertical)
            card.border_title = _VIEW_TITLES[self._active_view]

        self._apply_responsive_layout(self.size.width)
        probes = await self.manager.initialize()
        if base is not None:
            for bar in base.query(ControllerBar):
                bar.update_probes(probes)

        for cid, probe in probes.items():
            if not probe.available:
                self.notify(
                    f"控制器 {cid} 不可用: {probe.detail}",
                    severity="warning",
                    timeout=6,
                )

        await self._refresh_services()
        self.set_interval(self.manager.config.ui.refresh_interval_sec, self._periodic_refresh)
        self.set_interval(1.0, self._tick_task_timer)
        if base is not None:
            for pane in base.query(ServiceListPane):
                pane.focus_table()

    async def on_unmount(self) -> None:
        self._shutting_down = True
        base = self._main_screen
        if base is not None:
            for pane in base.query(LogViewerPane):
                await pane.stop_stream()
        await self.manager.close()

    def on_resize(self, event: Resize) -> None:
        self._apply_responsive_layout(event.size.width)

    def _apply_responsive_layout(self, width: int) -> None:
        base = self._main_screen
        if base is None or self._shutting_down:
            return
        workspaces = list(base.query("#workspace"))
        if not workspaces:
            return
        workspace = workspaces[0]
        workspace.set_class(width >= 110, "layout-wide")
        workspace.set_class(80 <= width < 110, "layout-narrow")
        workspace.set_class(width < 80, "layout-compact")
        workspace.set_class(self._zen_mode, "zen-mode")
        for svc_pane in base.query(ServiceListPane):
            svc_pane.set_compact_mode(width < 80)

    def _set_active_view(self, view_id: str) -> None:
        base = self._main_screen
        if base is None or view_id not in _VIEW_TITLES:
            return
        self._active_view = view_id
        base.query_one("#content-switcher", ContentSwitcher).current = view_id
        base.query_one(ServiceHeader).set_active_view(view_id)
        card = base.query_one("#content-card", Vertical)
        card.border_title = _VIEW_TITLES[view_id]
        if view_id == "view-logs":
            card.border_subtitle = base.query_one(LogViewerPane).current_subtitle
        else:
            svc = self.selected_service
            card.border_subtitle = svc.display_name if svc is not None else ""

    def _is_typing(self) -> bool:
        return isinstance(self.focused, Input)

    async def _periodic_refresh(self) -> None:
        if not self._shutting_down:
            await self._refresh_services()

    def _tick_task_timer(self) -> None:
        base = self._main_screen
        if base is None or self._shutting_down:
            return
        for header in base.query(ServiceHeader):
            header.refresh_task_timer()

    async def _refresh_services(self) -> None:
        if self._shutting_down or self._refresh_lock.locked():
            return
        base = self._main_screen
        if base is None:
            return

        async with self._refresh_lock:
            items, errors = await self.manager.refresh_services(
                controller_id=self._active_controller_id,
                include_all=not self._focus_only,
            )
            if self._shutting_down or not list(base.query(ServiceListPane)):
                return

            self._services = items
            for err in errors:
                self.notify(err, severity="error", timeout=5)

            running = sum(1 for item in items if item.summary.status is ServiceStatus.RUNNING)
            failed = sum(
                1
                for item in items
                if item.summary.status in {ServiceStatus.FAILED, ServiceStatus.DEGRADED}
                or item.crash_loop.is_crash_loop
            )
            base.query_one(ControllerBar).update_state(
                active_controller=self._active_controller_id,
                focus_only=self._focus_only,
                running=running,
                failed=failed,
                total=len(items),
            )
            base.query_one(ServiceListPane).set_services(items)

            current = self.selected_service
            if current is not None:
                task = self.manager.tasks.get_task(current.ref.controller_id, current.ref)
                actions = self.manager.list_service_actions(current.ref)
                await base.query_one(ServiceHeader).update_service(current, task, actions)
                await base.query_one(LogViewerPane).set_service(
                    current.ref,
                    invocation_id=current.summary.invocation_id,
                    force_reload=False,
                )
            elif not items:
                self._selected_ref = None
                await base.query_one(ServiceHeader).update_service(None, None, [])
                await base.query_one(LogViewerPane).set_service(None)

    async def _load_selected_details(self, ref: ServiceRef) -> None:
        base = self._main_screen
        if base is None or self._shutting_down:
            return
        current = self.manager.get_cached_service(ref)
        task = self.manager.tasks.get_task(ref.controller_id, ref)
        actions = self.manager.list_service_actions(ref)
        await base.query_one(ServiceHeader).update_service(current, task, actions)

        await base.query_one(LogViewerPane).set_service(
            ref,
            invocation_id=current.summary.invocation_id if current else None,
            force_reload=True,
        )

        self.run_worker(
            self._fetch_detail_and_config(ref),
            name=f"detail:{ref.key}",
            exclusive=True,
        )

    async def _fetch_detail_and_config(self, ref: ServiceRef) -> None:
        base = self._main_screen
        if base is None or self._shutting_down:
            return
        try:
            detail, doc = await asyncio.gather(
                self.manager.get_detail(ref),
                self.manager.get_config(ref),
                return_exceptions=True,
            )
            if self._shutting_down or ref != self._selected_ref or not list(base.query(OverviewPane)):
                return
            actions = self.manager.list_service_actions(ref)
            if not isinstance(detail, BaseException):
                await base.query_one(OverviewPane).update_detail(detail, actions)
            if not isinstance(doc, BaseException):
                base.query_one(ConfigPane).update_document(doc)
        except Exception as exc:
            self.notify(f"加载详情失败: {exc}", severity="warning")

    # Widget event handlers
    async def on_service_list_pane_service_selected(
        self,
        event: ServiceListPane.ServiceSelected,
    ) -> None:
        self._selected_ref = event.ref
        await self._load_selected_details(event.ref)

    async def on_controller_bar_controller_selected(
        self,
        event: ControllerBar.ControllerSelected,
    ) -> None:
        self._active_controller_id = event.controller_id
        await self._refresh_services()

    async def on_controller_bar_focus_toggled(self, _: ControllerBar.FocusToggled) -> None:
        await self.action_toggle_focus()

    async def on_service_header_action_requested(
        self,
        event: ServiceHeader.ActionRequested,
    ) -> None:
        await self.request_service_action(event.ref, event.action_id)

    def on_service_header_view_requested(self, event: ServiceHeader.ViewRequested) -> None:
        self._set_active_view(event.view_id)

    async def on_overview_pane_action_requested(
        self,
        event: OverviewPane.ActionRequested,
    ) -> None:
        await self.request_service_action(event.ref, event.action_id)

    def on_log_viewer_pane_status_changed(self, event: LogViewerPane.StatusChanged) -> None:
        base = self._main_screen
        if base is not None and self._active_view == "view-logs":
            base.query_one("#content-card", Vertical).border_subtitle = event.subtitle

    def on_log_viewer_pane_ready_matched(self, event: LogViewerPane.ReadyMatched) -> None:
        svc = self.manager.get_cached_service(event.ref)
        name = svc.display_name if svc else event.ref.name
        new_pid = svc.summary.pid if svc else None
        pid_hint = (
            f" · PID {event.task.old_pid or '-'} → {new_pid or '-'}"
            if new_pid or event.task.old_pid
            else ""
        )
        self.notify(
            f"✓ {name} 已就绪 ({event.task.elapsed_sec:.1f}s{pid_hint})",
            title="服务就绪",
            severity="information",
            timeout=6,
        )

    async def on_shortcut_bar_shortcut_clicked(self, event: ShortcutBar.ShortcutClicked) -> None:
        await self.run_action(event.action_name)

    async def on_config_pane_edit_requested(self, event: ConfigPane.EditRequested) -> None:
        doc: ConfigDocument = event.doc
        if not self.manager.config.ui.allow_edit_config or not doc.editable:
            self.notify("当前配置不允许编辑单元文件", severity="warning")
            return

        def _after_confirm(confirmed: bool | None) -> None:
            if not confirmed:
                return
            editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "nano"
            cmd = [*shlex.split(editor), doc.path]
            with self.suspend():
                subprocess.run(cmd, check=False)
            self.notify(
                "编辑器已退出，如修改了 systemd unit 请按 Ctrl+P 执行 Daemon Reload",
                timeout=6,
            )
            if self._selected_ref is not None:
                self.run_worker(self._fetch_detail_and_config(self._selected_ref), exclusive=True)

        self.push_screen(
            ConfirmActionModal(
                title="编辑生产配置文件",
                body=f"即将挂起 TUI 并用外部编辑器打开:\n{doc.path}\n\n确认继续？",
                danger=DangerLevel.CONFIRM,
            ),
            callback=_after_confirm,
        )

    # Action execution flow (with 3-tier safety guardrails)
    async def request_service_action(self, ref: ServiceRef, action_id: str) -> None:
        actions = self.manager.list_service_actions(ref)
        found: tuple[ActionDef, object] | None = None
        for act, dec in actions:
            if act.id == action_id:
                found = (act, dec)
                break
        if found is None:
            self.notify(f"当前服务不支持动作: {action_id}", severity="warning")
            return

        action, decision = found
        if not decision.allowed:
            self.notify(decision.reason or "动作被安全策略禁止", severity="error")
            return

        svc = self.manager.get_cached_service(ref)
        display_name = svc.display_name if svc else ref.name

        def _dispatch() -> None:
            try:
                task = self.manager.start_action(ref.controller_id, action, ref=ref)
            except TaskAlreadyRunningError as exc:
                self.notify(str(exc), severity="warning")
                return
            self.notify(f"已提交 {action.label}: {display_name}", timeout=3)
            base = self._main_screen
            if base is not None and self._selected_ref == ref and svc is not None:
                self.run_worker(
                    base.query_one(ServiceHeader).update_service(svc, task),
                    exclusive=False,
                )
                self._set_active_view("view-logs")

        if decision.danger is DangerLevel.SAFE:
            _dispatch()
            return

        body = (
            f"目标服务: {display_name} ({ref.name})\n"
            f"控制器: {ref.controller_id}\n"
            f"操作: {action.label} — {action.description}"
        )
        if decision.danger is DangerLevel.STRICT:
            body += f"\n\n[受保护服务] 请输入 `{decision.confirm_token}` 确认执行。"

        self.push_screen(
            ConfirmActionModal(
                title=f"确认执行 {action.label}",
                body=body,
                danger=decision.danger,
                confirm_token=decision.confirm_token,
            ),
            callback=lambda ok: _dispatch() if ok else None,
        )

    async def request_controller_action(self, controller_id: str, action_id: str) -> None:
        target_pair = None
        for ctrl, action, decision in self.manager.list_controller_actions(controller_id):
            if ctrl.id == controller_id and action.id == action_id:
                target_pair = (ctrl, action, decision)
                break
        if target_pair is None:
            self.notify(f"控制器 {controller_id} 不支持动作: {action_id}", severity="warning")
            return

        ctrl, action, decision = target_pair
        if not decision.allowed:
            self.notify(decision.reason or "动作被禁止", severity="error")
            return

        def _dispatch() -> None:
            try:
                self.manager.start_action(ctrl.id, action, ref=None)
            except TaskAlreadyRunningError as exc:
                self.notify(str(exc), severity="warning")
                return
            self.notify(f"已提交 [{ctrl.display_name}] {action.label}", timeout=3)

        if decision.danger is DangerLevel.SAFE:
            _dispatch()
            return

        self.push_screen(
            ConfirmActionModal(
                title=f"确认执行 [{ctrl.display_name}] {action.label}",
                body=action.description,
                danger=decision.danger,
                confirm_token=decision.confirm_token,
            ),
            callback=lambda ok: _dispatch() if ok else None,
        )

    async def _on_task_finished(self, task: ActionTask) -> None:
        if self._shutting_down:
            return
        target = task.ref.name if task.ref else task.controller_id
        if task.ref is not None:
            svc = self.manager.get_cached_service(task.ref)
            if svc is not None:
                target = svc.display_name

        if task.state is TaskState.SUCCEEDED:
            self.notify(
                f"✓ {target}: {task.result.message if task.result else task.action.label}",
                severity="information",
                timeout=5,
            )
        elif task.state is TaskState.FAILED:
            self.notify(
                f"✖ {target}: {task.result.message if task.result else '执行失败'}",
                severity="error",
                timeout=8,
            )
        await self._refresh_services()
        if task.ref is not None and task.ref == self._selected_ref:
            self.run_worker(self._fetch_detail_and_config(task.ref), exclusive=True)

    # Global keybinding actions
    def action_cursor_down(self) -> None:
        base = self._main_screen
        if base is None or self._is_typing():
            return
        base.query_one(ServiceListPane).move_cursor(1)

    def action_cursor_up(self) -> None:
        base = self._main_screen
        if base is None or self._is_typing():
            return
        base.query_one(ServiceListPane).move_cursor(-1)

    def action_tab_logs(self) -> None:
        if not self._is_typing():
            self._set_active_view("view-logs")

    def action_tab_overview(self) -> None:
        if not self._is_typing():
            self._set_active_view("view-overview")

    def action_tab_config(self) -> None:
        if not self._is_typing():
            self._set_active_view("view-config")

    def action_toggle_zen(self) -> None:
        if self._is_typing():
            return
        self._zen_mode = not self._zen_mode
        self._apply_responsive_layout(self.size.width)

    async def action_toggle_focus(self) -> None:
        if self._is_typing():
            return
        self._focus_only = not self._focus_only
        await self._refresh_services()

    async def action_cycle_controller(self) -> None:
        if self._is_typing():
            return
        options: list[str | None] = [None, *(c.id for c in self.manager.controllers)]
        try:
            idx = options.index(self._active_controller_id)
        except ValueError:
            idx = 0
        self._active_controller_id = options[(idx + 1) % len(options)]
        await self._refresh_services()

    async def action_refresh_now(self) -> None:
        await self._refresh_services()
        self.notify("已刷新服务状态", timeout=2)

    async def action_restart_service(self) -> None:
        if not self._is_typing() and self._selected_ref is not None:
            await self.request_service_action(self._selected_ref, "restart")

    async def action_start_service(self) -> None:
        if not self._is_typing() and self._selected_ref is not None:
            await self.request_service_action(self._selected_ref, "start")

    async def action_stop_service(self) -> None:
        if not self._is_typing() and self._selected_ref is not None:
            await self.request_service_action(self._selected_ref, "stop")

    async def action_reload_service(self) -> None:
        if not self._is_typing() and self._selected_ref is not None:
            await self.request_service_action(self._selected_ref, "reload")

    def action_focus_search(self) -> None:
        base = self._main_screen
        if base is None or self._is_typing():
            return
        if self.focused is not None and self.focused.id == "service-table":
            base.query_one(ServiceListPane).focus_search()
            return
        if self._active_view == "view-logs":
            base.query_one(LogViewerPane).focus_search()
        else:
            base.query_one(ServiceListPane).focus_search()

    def action_toggle_pause(self) -> None:
        base = self._main_screen
        if base is not None and not self._is_typing():
            base.query_one(LogViewerPane).toggle_pause()

    async def action_toggle_follow(self) -> None:
        base = self._main_screen
        if base is not None and not self._is_typing():
            await base.query_one(LogViewerPane).toggle_follow()

    async def action_cycle_log_range(self) -> None:
        base = self._main_screen
        if base is not None and not self._is_typing():
            await base.query_one(LogViewerPane).cycle_time_range()

    def action_cycle_log_level(self) -> None:
        base = self._main_screen
        if base is not None and not self._is_typing():
            base.query_one(LogViewerPane).cycle_level()

    def action_copy_logs(self) -> None:
        base = self._main_screen
        if base is None or self._is_typing():
            return
        text = base.query_one(LogViewerPane).get_filtered_plain_text()
        if not text:
            self.notify("当前没有可复制的日志", severity="warning")
            return
        self.copy_to_clipboard(text)
        line_count = text.count("\n") + 1
        self.notify(f"已通过 OSC 52 复制 {line_count} 行日志到剪贴板", timeout=3)

    def action_export_logs(self) -> None:
        base = self._main_screen
        if base is None or self._is_typing():
            return
        text = base.query_one(LogViewerPane).get_filtered_plain_text()
        if not text:
            self.notify("当前没有可导出的日志", severity="warning")
            return
        slug = self._selected_ref.name.replace("/", "_") if self._selected_ref else "logs"
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = Path(f"/tmp/servo-{slug}-{ts}.log")
        try:
            out_path.write_text(text + "\n", encoding="utf-8")
        except OSError as exc:
            self.notify(f"导出失败: {exc}", severity="error")
            return
        self.notify(f"已导出至 {out_path}", timeout=5)

    def action_show_help(self) -> None:
        if not self._is_typing():
            self.push_screen(HelpModal())

    def action_show_audit(self) -> None:
        if not self._is_typing():
            records = self.manager.audit.read_recent(limit=80)
            self.push_screen(AuditModal(records, str(self.manager.audit.path)))
