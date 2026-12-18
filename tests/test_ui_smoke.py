"""End-to-end Textual Pilot UI smoke tests against MockController."""

from __future__ import annotations

from textual.containers import Container
from textual.widgets import Button, ContentSwitcher, Input

from servo.__main__ import build_mock_config
from servo.controllers import ControllerRegistry
from servo.core import ServiceManager
from servo.ui import ServoApp
from servo.ui.modals import ConfirmActionModal, HelpModal
from servo.ui.widgets import LogViewerPane, ServiceListPane


def _create_app(tmp_path) -> ServoApp:
    cfg = build_mock_config()
    cfg.audit_path = tmp_path / "audit.jsonl"
    for c in cfg.controllers:
        c.options["action_speed"] = 25.0
    controllers = ControllerRegistry(load_entry_points=False).create_all(cfg.controllers)
    manager = ServiceManager(config=cfg, controllers=controllers)
    return ServoApp(manager)


async def test_responsive_layout_transparent_and_zen_mode(tmp_path) -> None:
    app = _create_app(tmp_path)
    async with app.run_test(size=(140, 40)) as pilot:
        await pilot.pause(0.2)
        assert app.screen.has_class("transparent-bg")
        ws = app.query_one("#workspace", Container)
        assert ws.has_class("layout-wide")
        assert not ws.has_class("layout-narrow")

        # Verify top bar tabs and right summary all fit cleanly inside viewport
        for wid in ("#ctrl-tab-all", "#ctrl-tab-user-systemd", "#ctrl-tab-pm2", "#ctrl-focus-pill", "#ctrl-summary"):
            w = app.query_one(wid)
            assert w.region.width > 0
            assert w.region.right <= 140

        # Verify inline view switcher chips in Style B status card fit inside viewport
        for vid in ("#chip-view-logs", "#chip-view-overview", "#chip-view-config"):
            w = app.query_one(vid)
            assert w.region.width > 0
            assert w.region.right <= 140

        # Toggle Zen mode
        await pilot.press("z")
        assert ws.has_class("zen-mode")
        await pilot.press("z")
        assert not ws.has_class("zen-mode")

    # Narrow terminal switches to stacked layout automatically
    app_narrow = _create_app(tmp_path)
    async with app_narrow.run_test(size=(95, 35)) as pilot:
        await pilot.pause(0.2)
        ws = app_narrow.query_one("#workspace", Container)
        assert ws.has_class("layout-narrow")

    # Compact terminal enables compact service table mode
    app_compact = _create_app(tmp_path)
    async with app_compact.run_test(size=(70, 30)) as pilot:
        await pilot.pause(0.2)
        ws = app_compact.query_one("#workspace", Container)
        assert ws.has_class("layout-compact")


async def test_views_help_and_log_filter(tmp_path) -> None:
    app = _create_app(tmp_path)
    async with app.run_test(size=(130, 38)) as pilot:
        await pilot.pause(0.25)
        switcher = app.query_one("#content-switcher", ContentSwitcher)
        assert switcher.current == "view-logs"

        await pilot.press("2")
        assert switcher.current == "view-overview"
        await pilot.press("3")
        assert switcher.current == "view-config"
        await pilot.press("1")
        assert switcher.current == "view-logs"

        # Cycle log level and pause
        log_pane = app.query_one(LogViewerPane)
        await pilot.press("l")
        assert log_pane._client_filter.min_level.name == "INFO"
        await pilot.press("space")
        assert log_pane._paused is True
        await pilot.press("space")
        assert log_pane._paused is False

        # Help modal opens and closes
        await pilot.press("?")
        assert isinstance(app.screen, HelpModal)
        await pilot.press("escape")
        assert not isinstance(app.screen, HelpModal)


async def test_strict_service_requires_typed_token(tmp_path) -> None:
    app = _create_app(tmp_path)
    async with app.run_test(size=(130, 38)) as pilot:
        await pilot.pause(0.25)
        svc_list = app.query_one(ServiceListPane)

        target_idx = next(
            i for i, ref in enumerate(svc_list._visible_refs) if ref.name == "LunariumBot.NET.DB.service"
        )
        svc_list.move_cursor(target_idx - svc_list.query_one("#service-table").cursor_row)
        await pilot.pause(0.15)
        assert app.selected_service is not None
        assert app.selected_service.display_name == "Database"

        await pilot.press("x")
        await pilot.pause(0.1)
        assert isinstance(app.screen, ConfirmActionModal)
        confirm_btn = app.screen.query_one("#btn-confirm", Button)
        assert confirm_btn.disabled is True

        token_input = app.screen.query_one("#confirm-token-input", Input)
        token_input.value = "wrong"
        await pilot.pause(0.05)
        assert confirm_btn.disabled is True

        token_input.value = "Database"
        await pilot.pause(0.05)
        assert confirm_btn.disabled is False

        await pilot.press("escape")
        await pilot.pause(0.05)
        assert not isinstance(app.screen, ConfirmActionModal)


async def test_confirm_restart_completes_and_controller_cycle(tmp_path) -> None:
    app = _create_app(tmp_path)
    async with app.run_test(size=(130, 38)) as pilot:
        await pilot.pause(0.25)
        svc_list = app.query_one(ServiceListPane)

        target_idx = next(
            i for i, ref in enumerate(svc_list._visible_refs) if ref.name == "lunariumbot-archive.service"
        )
        svc_list.move_cursor(target_idx - svc_list.query_one("#service-table").cursor_row)
        await pilot.pause(0.15)
        assert app.selected_service is not None
        old_pid = app.selected_service.summary.pid

        await pilot.press("r")
        await pilot.pause(0.1)
        assert isinstance(app.screen, ConfirmActionModal)
        await pilot.press("y")
        await pilot.pause(0.35)

        assert not isinstance(app.screen, ConfirmActionModal)
        records = app.manager.audit.read_recent()
        assert any(r.action_id == "restart" and r.ok for r in records)
        assert app.selected_service.summary.pid != old_pid

        # Cycle controllers: All -> user-systemd -> pm2 -> All
        assert app.active_controller_id is None
        await pilot.press("c")
        await pilot.pause(0.1)
        assert app.active_controller_id == "user-systemd"
        await pilot.press("c")
        await pilot.pause(0.1)
        assert app.active_controller_id == "pm2"
        assert len(svc_list._visible_refs) == 1
        assert svc_list._visible_refs[0].name == "web-dashboard"


async def test_periodic_refresh_and_rebuild_never_flicker_non_first_service(tmp_path) -> None:
    app = _create_app(tmp_path)
    async with app.run_test(size=(130, 38)) as pilot:
        await pilot.pause(0.25)
        svc_list = app.query_one(ServiceListPane)
        log_pane = app.query_one(LogViewerPane)

        # Select Archive (row index > 0, while row 0 is Database)
        archive_idx = next(
            i for i, ref in enumerate(svc_list._visible_refs) if ref.name == "lunariumbot-archive.service"
        )
        assert archive_idx > 0
        svc_list.move_cursor(archive_idx - svc_list.query_one("#service-table").cursor_row)
        await pilot.pause(0.25)

        assert app.selected_service is not None
        assert app.selected_service.ref.name == "lunariumbot-archive.service"
        gen_before = log_pane._stream_gen

        # Multiple periodic refreshes must NOT reset log stream or flash row 0 (Database)
        for _ in range(3):
            await app._refresh_services()
            await pilot.pause(0.1)

        assert app.selected_service.ref.name == "lunariumbot-archive.service"
        assert log_pane._stream_gen == gen_before
        assert all("DB.service" not in e.message for e in log_pane._buffer)

        # Toggle focus/all (forces table rebuild) while Archive remains present
        await pilot.press("a")
        await pilot.pause(0.15)
        await pilot.press("a")
        await pilot.pause(0.15)

        assert app.selected_service.ref.name == "lunariumbot-archive.service"
        assert log_pane._stream_gen == gen_before
        assert all("DB.service" not in e.message for e in log_pane._buffer)


async def test_quit_cleanly_after_service_action_without_shadowing_widget_task(tmp_path) -> None:
    app = _create_app(tmp_path)
    async with app.run_test(size=(130, 38)) as pilot:
        await pilot.pause(0.25)
        svc_list = app.query_one(ServiceListPane)

        target_idx = next(
            i for i, ref in enumerate(svc_list._visible_refs) if ref.name == "lunariumbot-archive.service"
        )
        svc_list.move_cursor(target_idx - svc_list.query_one("#service-table").cursor_row)
        await pilot.pause(0.15)

        await pilot.press("r")
        await pilot.pause(0.1)
        await pilot.press("y")
        await pilot.pause(0.35)

        # Stay on the restarted service (ActionTask attached to ServiceHeader) and quit via 'q'
        await pilot.press("q")
        await pilot.pause(0.1)
