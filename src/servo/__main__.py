"""CLI entry point for Lunarium.Servo (`servo`)."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from servo import __version__
from servo.controllers import ControllerRegistry
from servo.core import (
    ConfigError,
    ControllerConfig,
    LogParserConfig,
    ProtectionLevel,
    ServiceManager,
    ServiceOverlayConfig,
    ServoConfig,
    UiConfig,
    load_config,
)


def build_mock_config() -> ServoConfig:
    """Create a rich multi-controller demo config for local testing without systemd/PM2."""
    return ServoConfig(
        ui=UiConfig(timezone="Asia/Shanghai", refresh_interval_sec=1.5),
        controllers=[
            ControllerConfig(
                id="user-systemd",
                type="mock",
                display_name="systemd --user (mock)",
                focus_patterns=["lunariumbot-*.service", "LunariumBot.NET.DB.service"],
                default_focus_only=True,
                options={"flavor": "systemd", "action_speed": 1.0},
            ),
            ControllerConfig(
                id="pm2",
                type="mock",
                display_name="pm2 (mock)",
                focus_patterns=[],
                default_focus_only=False,
                options={"flavor": "pm2", "action_speed": 1.0},
            ),
        ],
        log_parsers={
            "lunarium": LogParserConfig(
                name="lunarium",
                type="regex",
                pattern=r"\[(?P<level>TRC|DBG|INF|WRN|ERR|FTL)\]",
            )
        },
        services={
            "user-systemd:lunariumbot-archive.service": ServiceOverlayConfig(
                ref_key="user-systemd:lunariumbot-archive.service",
                alias="Archive",
                group="Lunarium",
                log_parser="lunarium",
                ready_pattern="🎉 Bot 已就绪",
            ),
            "user-systemd:lunariumbot-ticket.service": ServiceOverlayConfig(
                ref_key="user-systemd:lunariumbot-ticket.service",
                alias="Ticket",
                group="Lunarium",
                log_parser="lunarium",
                ready_pattern="🎉 Bot 已就绪",
            ),
            "user-systemd:lunariumbot-datacenter.service": ServiceOverlayConfig(
                ref_key="user-systemd:lunariumbot-datacenter.service",
                alias="DataCenter",
                group="Lunarium",
                log_parser="lunarium",
                ready_pattern="Listener",
            ),
            "user-systemd:LunariumBot.NET.DB.service": ServiceOverlayConfig(
                ref_key="user-systemd:LunariumBot.NET.DB.service",
                alias="Database",
                group="Infra",
                protection=ProtectionLevel.STRICT,
                ready_pattern="ready to accept connections",
            ),
            "pm2:web-dashboard": ServiceOverlayConfig(
                ref_key="pm2:web-dashboard",
                alias="WebDashboard",
                group="PM2",
                log_parser="lunarium",
            ),
        },
    )


async def _run_check(manager: ServiceManager, *, include_all: bool) -> int:
    probes = await manager.initialize()
    any_ok = False
    print(f"Lunarium.Servo {__version__} — 环境与控制器检查")
    print("-" * 56)
    for ctrl in manager.controllers:
        res = probes[ctrl.id]
        mark = "OK  " if res.available else "FAIL"
        any_ok = any_ok or res.available
        ro = " [RO]" if ctrl.read_only else ""
        ver = f" ({res.version})" if res.version else ""
        print(f"[{mark}] {ctrl.id:<16} {ctrl.display_name}{ro}{ver} -> {res.detail}")

    services, errors = await manager.refresh_services(include_all=include_all)
    print("-" * 56)
    print(f"发现服务: {len(services)} 个")
    for item in services:
        s = item.summary
        print(
            f"  {item.ref.controller_id:<14} {item.display_name:<20} "
            f"{s.raw_status:<22} pid={s.pid or '-'}"
        )
    for err in errors:
        print(f"ERROR: {err}", file=sys.stderr)

    await manager.close()
    return 0 if any_ok else 1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="servo",
        description="Lunarium.Servo — 模块化交互式生产服务控制 TUI",
    )
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=None,
        help="指定 TOML 配置文件路径（默认 ~/.config/lunarium-servo/config.toml）",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="使用内置 Mock 控制器启动演示模式（systemd + pm2 多控制器预览）",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="仅校验配置并探测控制器与服务列表，不启动交互界面",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        dest="include_all",
        help="配合 --check 使用，列出全部服务而非仅关注列表",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"lunarium-servo {__version__}",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        config = build_mock_config() if args.mock else load_config(args.config)
        registry = ControllerRegistry()
        controllers = registry.create_all(config.controllers)
    except ConfigError as exc:
        print(f"配置错误: {exc}", file=sys.stderr)
        return 2

    manager = ServiceManager(config=config, controllers=controllers)

    if args.check:
        return asyncio.run(_run_check(manager, include_all=args.include_all))

    from servo.ui import ServoApp

    app = ServoApp(manager)
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
