"""TOML configuration loading and validation."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from enum import StrEnum
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from servo.models import ServiceRef

DEFAULT_CONFIG_PATH = Path("~/.config/lunarium-servo/config.toml")
DEFAULT_AUDIT_PATH = Path("~/.local/state/lunarium-servo/audit.jsonl")


class ConfigError(ValueError):
    """Raised when a Servo configuration file cannot be parsed or validated."""


class ProtectionLevel(StrEnum):
    """Per-service operational guardrail tier."""

    NORMAL = "normal"
    STRICT = "strict"
    READONLY = "readonly"


@dataclass(slots=True)
class UiConfig:
    """User interface, rendering, and log display settings."""

    timezone: str = "local"
    refresh_interval_sec: float = 2.0
    log_buffer_lines: int = 5000
    log_initial_lines: int = 300
    allow_edit_config: bool = False
    transparent: bool = True
    theme: str = "textual-dark"
    custom_tcss: str | None = None

    def resolve_tzinfo(self) -> tzinfo:
        if self.timezone.lower() == "local":
            local_tz = datetime.now().astimezone().tzinfo
            return local_tz or ZoneInfo("UTC")
        return ZoneInfo(self.timezone)


@dataclass(slots=True)
class ControllerConfig:
    """Generic controller instantiation settings."""

    id: str
    type: str
    display_name: str | None = None
    enabled: bool = True
    read_only: bool | None = None
    focus_patterns: list[str] = field(default_factory=list)
    default_focus_only: bool = True
    options: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class LogParserConfig:
    """Declarative custom log parser definition."""

    name: str
    type: str = "regex"
    pattern: str = ""
    level_map: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class ServiceOverlayConfig:
    """Optional user-defined metadata overlaid on a discovered service."""

    ref_key: str
    alias: str | None = None
    group: str | None = None
    log_parser: str | None = None
    ready_pattern: str | None = None
    protection: ProtectionLevel = ProtectionLevel.NORMAL
    action_timeout_sec: float | None = None


@dataclass(slots=True)
class ServoConfig:
    """Complete validated application configuration."""

    ui: UiConfig = field(default_factory=UiConfig)
    controllers: list[ControllerConfig] = field(default_factory=list)
    log_parsers: dict[str, LogParserConfig] = field(default_factory=dict)
    services: dict[str, ServiceOverlayConfig] = field(default_factory=dict)
    audit_path: Path = field(default_factory=lambda: DEFAULT_AUDIT_PATH.expanduser())
    source_path: Path | None = None

    def get_service_overlay(self, ref: ServiceRef) -> ServiceOverlayConfig | None:
        return self.services.get(ref.key) or self.services.get(ref.name)

    @classmethod
    def default(cls) -> ServoConfig:
        """Zero-config default: inspect local user systemd without requiring a config file."""
        return cls(
            ui=UiConfig(),
            controllers=[
                ControllerConfig(
                    id="user-systemd",
                    type="systemd",
                    display_name="systemd --user",
                    focus_patterns=[],
                    default_focus_only=False,
                    options={"scope": "user"},
                )
            ],
        )


def resolve_config_path(explicit: Path | str | None = None) -> Path | None:
    """Locate config file from CLI arg, SERVO_CONFIG env var, or XDG default."""
    if explicit is not None:
        return Path(explicit).expanduser()

    env_val = os.environ.get("SERVO_CONFIG")
    if env_val:
        return Path(env_val).expanduser()

    xdg_home = os.environ.get("XDG_CONFIG_HOME")
    default_path = (
        Path(xdg_home) / "lunarium-servo" / "config.toml"
        if xdg_home
        else DEFAULT_CONFIG_PATH.expanduser()
    )
    return default_path if default_path.exists() else None


def load_config(path: Path | str | None = None) -> ServoConfig:
    """Load and validate configuration from TOML, or return zero-config defaults."""
    resolved = resolve_config_path(path)
    if resolved is None:
        return ServoConfig.default()

    if not resolved.exists():
        raise ConfigError(f"配置文件不存在: {resolved}")

    try:
        raw_text = resolved.read_text(encoding="utf-8")
        data = tomllib.loads(raw_text)
    except OSError as exc:
        raise ConfigError(f"无法读取配置文件 {resolved}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"配置文件 TOML 语法错误 ({resolved}): {exc}") from exc

    return parse_config_dict(data, source_path=resolved)


def parse_config_dict(data: dict[str, Any], *, source_path: Path | None = None) -> ServoConfig:
    """Validate an already-parsed TOML dict into a ServoConfig."""
    if not isinstance(data, dict):
        raise ConfigError("配置顶层必须是 TOML 表")

    ui = _parse_ui(data.get("ui", {}))
    log_parsers = _parse_log_parsers(data.get("log_parsers", {}))
    controllers = _parse_controllers(data.get("controllers"))
    services = _parse_services(data.get("services", {}), log_parsers)

    audit_raw = data.get("audit_path")
    if audit_raw is not None:
        if not isinstance(audit_raw, str) or not audit_raw.strip():
            raise ConfigError("audit_path 必须是非空字符串路径")
        audit_path = Path(audit_raw).expanduser()
    else:
        xdg_state = os.environ.get("XDG_STATE_HOME")
        audit_path = (
            Path(xdg_state) / "lunarium-servo" / "audit.jsonl"
            if xdg_state
            else DEFAULT_AUDIT_PATH.expanduser()
        )

    return ServoConfig(
        ui=ui,
        controllers=controllers,
        log_parsers=log_parsers,
        services=services,
        audit_path=audit_path,
        source_path=source_path,
    )


def _parse_ui(raw: Any) -> UiConfig:
    if not isinstance(raw, dict):
        raise ConfigError("[ui] 必须是表")

    tz_name = raw.get("timezone", "local")
    if not isinstance(tz_name, str) or not tz_name.strip():
        raise ConfigError("ui.timezone 必须是非空字符串")
    if tz_name.lower() != "local":
        try:
            ZoneInfo(tz_name)
        except ZoneInfoNotFoundError as exc:
            raise ConfigError(f"无效的时区 ui.timezone={tz_name!r}") from exc

    refresh = float(raw.get("refresh_interval_sec", 2.0))
    if refresh < 0.5:
        raise ConfigError("ui.refresh_interval_sec 不能小于 0.5 秒")

    buf_lines = int(raw.get("log_buffer_lines", 5000))
    if buf_lines < 100:
        raise ConfigError("ui.log_buffer_lines 不能小于 100")

    init_lines = int(raw.get("log_initial_lines", 300))
    if init_lines < 10 or init_lines > buf_lines:
        raise ConfigError("ui.log_initial_lines 必须在 10 到 log_buffer_lines 之间")

    allow_edit = bool(raw.get("allow_edit_config", False))
    transparent = bool(raw.get("transparent", True))
    theme = str(raw.get("theme", "textual-dark"))
    custom_tcss_raw = raw.get("custom_tcss")
    custom_tcss = str(Path(custom_tcss_raw).expanduser()) if custom_tcss_raw else None

    return UiConfig(
        timezone=tz_name,
        refresh_interval_sec=refresh,
        log_buffer_lines=buf_lines,
        log_initial_lines=init_lines,
        allow_edit_config=allow_edit,
        transparent=transparent,
        theme=theme,
        custom_tcss=custom_tcss,
    )


def _parse_log_parsers(raw: Any) -> dict[str, LogParserConfig]:
    if not isinstance(raw, dict):
        raise ConfigError("[log_parsers] 必须是表")

    parsers: dict[str, LogParserConfig] = {}
    for name, body in raw.items():
        if not isinstance(body, dict):
            raise ConfigError(f"[log_parsers.{name}] 必须是表")
        parser_type = str(body.get("type", "regex"))
        if parser_type != "regex":
            raise ConfigError(f"不支持的日志解析器类型: {parser_type!r} (当前支持 'regex')")
        pattern = body.get("pattern", "")
        if not isinstance(pattern, str) or not pattern:
            raise ConfigError(f"[log_parsers.{name}].pattern 不能为空")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ConfigError(f"[log_parsers.{name}].pattern 正则非法: {exc}") from exc

        raw_map = body.get("level_map", {})
        if not isinstance(raw_map, dict):
            raise ConfigError(f"[log_parsers.{name}].level_map 必须是表")
        level_map = {str(k): str(v) for k, v in raw_map.items()}
        parsers[name] = LogParserConfig(
            name=name,
            type=parser_type,
            pattern=pattern,
            level_map=level_map,
        )
    return parsers


def _parse_controllers(raw: Any) -> list[ControllerConfig]:
    if raw is None:
        return ServoConfig.default().controllers
    if not isinstance(raw, list):
        raise ConfigError("[[controllers]] 必须是数组表")

    known_keys = {
        "id",
        "type",
        "display_name",
        "enabled",
        "read_only",
        "focus_patterns",
        "default_focus_only",
    }
    seen_ids: set[str] = set()
    result: list[ControllerConfig] = []

    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ConfigError(f"controllers[{idx}] 必须是表")
        cid = item.get("id")
        ctype = item.get("type")
        if not isinstance(cid, str) or not cid.strip():
            raise ConfigError(f"controllers[{idx}].id 必须是非空字符串")
        if cid in seen_ids:
            raise ConfigError(f"controllers 中存在重复的 id: {cid!r}")
        seen_ids.add(cid)

        if not isinstance(ctype, str) or not ctype.strip():
            raise ConfigError(f"controllers[{idx}].type 必须是非空字符串")

        focus_raw = item.get("focus_patterns", [])
        if not isinstance(focus_raw, list) or not all(isinstance(p, str) for p in focus_raw):
            raise ConfigError(f"controllers[{idx}].focus_patterns 必须是字符串数组")

        read_only_raw = item.get("read_only")
        read_only = bool(read_only_raw) if read_only_raw is not None else None
        default_focus_only = bool(item.get("default_focus_only", bool(focus_raw)))
        options = {k: v for k, v in item.items() if k not in known_keys}

        result.append(
            ControllerConfig(
                id=cid.strip(),
                type=ctype.strip(),
                display_name=str(item["display_name"]) if item.get("display_name") else None,
                enabled=bool(item.get("enabled", True)),
                read_only=read_only,
                focus_patterns=list(focus_raw),
                default_focus_only=default_focus_only,
                options=options,
            )
        )

    if not result:
        raise ConfigError("至少需要配置一个控制器")
    return result


def _parse_services(
    raw: Any,
    parsers: dict[str, LogParserConfig],
) -> dict[str, ServiceOverlayConfig]:
    if not isinstance(raw, dict):
        raise ConfigError("[services] 必须是表")

    overlays: dict[str, ServiceOverlayConfig] = {}
    for ref_key, body in raw.items():
        if not isinstance(body, dict):
            raise ConfigError(f"[services.{ref_key!r}] 必须是表")

        protection_raw = str(body.get("protection", "normal")).lower()
        try:
            protection = ProtectionLevel(protection_raw)
        except ValueError as exc:
            raise ConfigError(
                f"[services.{ref_key!r}].protection 无效: {protection_raw!r} "
                f"(可选 normal / strict / readonly)"
            ) from exc

        parser_name = body.get("log_parser")
        if parser_name is not None:
            parser_name = str(parser_name)
            if parser_name != "default" and parser_name not in parsers:
                raise ConfigError(
                    f"[services.{ref_key!r}].log_parser 引用了未定义的解析器: {parser_name!r}"
                )

        ready_pattern = body.get("ready_pattern")
        if ready_pattern is not None:
            ready_pattern = str(ready_pattern)
            try:
                re.compile(ready_pattern)
            except re.error as exc:
                raise ConfigError(
                    f"[services.{ref_key!r}].ready_pattern 正则非法: {exc}"
                ) from exc

        timeout_raw = body.get("action_timeout_sec")
        timeout_sec = float(timeout_raw) if timeout_raw is not None else None
        if timeout_sec is not None and timeout_sec <= 0:
            raise ConfigError(f"[services.{ref_key!r}].action_timeout_sec 必须大于 0")

        overlays[ref_key] = ServiceOverlayConfig(
            ref_key=ref_key,
            alias=str(body["alias"]) if body.get("alias") else None,
            group=str(body["group"]) if body.get("group") else None,
            log_parser=parser_name,
            ready_pattern=ready_pattern,
            protection=protection,
            action_timeout_sec=timeout_sec,
        )
    return overlays
