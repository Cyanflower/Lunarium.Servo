"""Tests for TOML configuration parsing and validation."""

from __future__ import annotations

import pytest

from servo.core.config import (
    ConfigError,
    ProtectionLevel,
    ServoConfig,
    load_config,
    parse_config_dict,
)
from servo.models import ServiceRef


def test_default_config_is_valid() -> None:
    cfg = ServoConfig.default()
    assert len(cfg.controllers) == 1
    assert cfg.controllers[0].type == "systemd"
    assert cfg.controllers[0].options["scope"] == "user"


def test_parse_full_config_and_service_overlay() -> None:
    cfg = parse_config_dict(
        {
            "ui": {
                "timezone": "Asia/Shanghai",
                "refresh_interval_sec": 1.5,
                "log_buffer_lines": 2000,
                "log_initial_lines": 200,
            },
            "controllers": [
                {
                    "id": "user-systemd",
                    "type": "systemd",
                    "scope": "user",
                    "focus_patterns": ["lunariumbot-*.service"],
                    "default_focus_only": True,
                }
            ],
            "log_parsers": {
                "lunarium": {
                    "type": "regex",
                    "pattern": r"\[(?P<level>INF|WRN|ERR)\]",
                }
            },
            "services": {
                "user-systemd:lunariumbot-archive.service": {
                    "alias": "Archive",
                    "group": "Lunarium",
                    "log_parser": "lunarium",
                    "ready_pattern": "Bot 已就绪",
                    "protection": "strict",
                }
            },
        }
    )

    assert cfg.ui.timezone == "Asia/Shanghai"
    assert cfg.controllers[0].options == {"scope": "user"}
    ref = ServiceRef("user-systemd", "lunariumbot-archive.service")
    overlay = cfg.get_service_overlay(ref)
    assert overlay is not None
    assert overlay.alias == "Archive"
    assert overlay.protection is ProtectionLevel.STRICT
    assert overlay.log_parser == "lunarium"


def test_invalid_timezone_raises() -> None:
    with pytest.raises(ConfigError, match="无效的时区"):
        parse_config_dict({"ui": {"timezone": "Mars/Olympus"}})


def test_duplicate_controller_id_raises() -> None:
    with pytest.raises(ConfigError, match="重复的 id"):
        parse_config_dict(
            {
                "controllers": [
                    {"id": "dup", "type": "systemd"},
                    {"id": "dup", "type": "mock"},
                ]
            }
        )


def test_unknown_parser_reference_raises() -> None:
    with pytest.raises(ConfigError, match="未定义的解析器"):
        parse_config_dict(
            {
                "controllers": [{"id": "c1", "type": "mock"}],
                "services": {"c1:svc": {"log_parser": "missing"}},
            }
        )


def test_missing_explicit_config_file_raises(tmp_path) -> None:
    with pytest.raises(ConfigError, match="配置文件不存在"):
        load_config(tmp_path / "does-not-exist.toml")
