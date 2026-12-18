"""Command Palette provider exposing controller, service, and UI actions dynamically."""

from __future__ import annotations

from collections.abc import AsyncIterator
from functools import partial

from textual.command import Hit, Hits, Provider


class ServoCommandProvider(Provider):
    """Feeds dynamic service actions, controller actions, and app utilities to Ctrl+P."""

    async def search(self, query: str) -> Hits:
        from servo.ui.app import ServoApp

        app = self.app
        if not isinstance(app, ServoApp):
            return

        matcher = self.matcher(query)
        candidates: list[tuple[str, str, object]] = []

        # 1. Selected service actions (dynamically discovered from its controller)
        selected = app.selected_service
        if selected is not None:
            for action, decision in app.manager.list_service_actions(selected.ref):
                status_tag = "" if decision.allowed else " [禁止]"
                title = f"{selected.display_name}: {action.label}{status_tag}"
                help_text = decision.reason if not decision.allowed else action.description
                candidates.append(
                    (
                        title,
                        help_text,
                        partial(app.request_service_action, selected.ref, action.id),
                    )
                )

        # 2. Controller-level actions (e.g. systemd daemon-reload, pm2 save)
        for ctrl, action, decision in app.manager.list_controller_actions(app.active_controller_id):
            status_tag = "" if decision.allowed else " [禁止]"
            title = f"[{ctrl.display_name}] {action.label}{status_tag}"
            help_text = decision.reason if not decision.allowed else action.description
            candidates.append(
                (
                    title,
                    help_text,
                    partial(app.request_controller_action, ctrl.id, action.id),
                )
            )

        # 3. Utility & layout commands
        candidates.extend(
            [
                ("刷新服务列表", "立即重新查询所有控制器状态", app.action_refresh_now),
                ("切换关注/全部服务", "在 focus_patterns 与全部服务间切换", app.action_toggle_focus),
                ("切换全屏日志 (Zen Mode)", "隐藏或显示服务列表栏", app.action_toggle_zen),
                ("复制当前过滤日志 (OSC 52)", "将当前视图日志写入本机剪贴板", app.action_copy_logs),
                ("导出当前过滤日志到文件", "导出至 /tmp/servo-*.log", app.action_export_logs),
                ("查看本地操作审计记录", "打开最近执行的控制命令记录", app.action_show_audit),
                ("快捷键帮助", "显示全部快捷键与安全护栏说明", app.action_show_help),
            ]
        )

        for title, help_text, callback in candidates:
            score = matcher.match(title)
            if score > 0:
                yield Hit(score, matcher.highlight(title), callback, help=help_text)

    async def discover(self) -> AsyncIterator[Hit]:
        async for hit in self.search(""):
            yield hit
