"""Rich text formatting helpers using 256-color-safe soft accents and log prefix deduplication."""

from __future__ import annotations

import re
from datetime import UTC, datetime, tzinfo

from rich.text import Text

from servo.models import LogEntry, LogLevel, ServiceStatus

_STATUS_STYLE: dict[ServiceStatus, tuple[str, str]] = {
    ServiceStatus.RUNNING: ("●", "bold #5fd7af"),
    ServiceStatus.STARTING: ("◐", "bold #87afff"),
    ServiceStatus.RELOADING: ("↻", "bold #87afff"),
    ServiceStatus.STOPPING: ("◑", "bold #ffd787"),
    ServiceStatus.STOPPED: ("○", "#767676"),
    ServiceStatus.DEGRADED: ("▲", "bold #ffd787"),
    ServiceStatus.FAILED: ("✖", "bold #ff5f87"),
    ServiceStatus.UNKNOWN: ("?", "#767676"),
}

_LEVEL_STYLE: dict[LogLevel, str] = {
    LogLevel.TRACE: "#585858",
    LogLevel.DEBUG: "#87afff",
    LogLevel.INFO: "#5fd7af",
    LogLevel.WARN: "bold #ffd787",
    LogLevel.ERROR: "bold #ff5f87",
    LogLevel.FATAL: "bold #eeeeee on #af005f",
    LogLevel.UNKNOWN: "#767676",
}

_LEADING_LEVEL_RE = re.compile(
    r"^(?:\x1b\[[0-9;]*[A-Za-z])*"
    r"\[(?:TRC|DBG|INF|WRN|ERR|FTL|TRACE|DEBUG|INFO|WARN|WARNING|ERROR|FATAL|CRITICAL)\]"
    r"(?:\x1b\[[0-9;]*[A-Za-z])*\s*",
    re.IGNORECASE,
)


def strip_leading_level_prefix(message: str) -> str:
    """Remove duplicate leading bracketed level tag (e.g. '[INF] ') when already shown in column."""
    return _LEADING_LEVEL_RE.sub("", message, count=1)


def format_bytes(size: int | None) -> str:
    if size is None or size < 0:
        return "-"
    units = ("B", "K", "M", "G", "T")
    val = float(size)
    for unit in units:
        if val < 1024.0 or unit == units[-1]:
            if unit in {"B", "K"}:
                return f"{val:.0f}{unit}"
            return f"{val:.1f}{unit}"
        val /= 1024.0
    return f"{size}B"


def format_uptime(started_at: datetime | None, *, now: datetime | None = None) -> str:
    if started_at is None:
        return "-"
    ref = now or datetime.now(UTC)
    delta = max(0, int((ref - started_at).total_seconds()))
    days, rem = divmod(delta, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    if days > 0:
        return f"{days}d{hours}h"
    if hours > 0:
        return f"{hours}h{minutes}m"
    if minutes > 0:
        return f"{minutes}m{seconds}s"
    return f"{seconds}s"


def format_status_icon(status: ServiceStatus, *, crash_loop: bool = False) -> Text:
    if crash_loop:
        return Text("⚠", style="bold #ff5f87")
    icon, style = _STATUS_STYLE.get(status, ("?", "#767676"))
    return Text(icon, style=style)


def format_status_pill(status: ServiceStatus, raw_status: str, *, crash_loop: bool = False) -> Text:
    icon, style = _STATUS_STYLE.get(status, ("?", "#767676"))
    text = Text()
    if crash_loop:
        text.append("⚠ ", style="bold #ff5f87")
        text.append(raw_status, style="bold #ff5f87")
    else:
        text.append(f"{icon} ", style=style)
        text.append(raw_status, style=style)
    return text


def format_log_entry(entry: LogEntry, tz: tzinfo) -> Text:
    """Render a LogEntry cleanly with deduplicated level badge and muted dividers."""
    line = Text()
    if entry.timestamp is not None:
        local_dt = entry.timestamp.astimezone(tz)
        today = datetime.now(tz).date()
        fmt = "%H:%M:%S" if local_dt.date() == today else "%m-%d %H:%M:%S"
        line.append(local_dt.strftime(fmt), style="#767676")
    else:
        line.append("--:--:--", style="#767676")

    line.append(" │ ", style="#444444")
    lvl_style = _LEVEL_STYLE.get(entry.level, "#767676")
    line.append(entry.level.short_label, style=lvl_style)
    line.append(" │ ", style="#444444")

    payload = (
        strip_leading_level_prefix(entry.message)
        if entry.level is not LogLevel.UNKNOWN
        else entry.message
    )
    msg_text = Text.from_ansi(payload)
    if not msg_text.spans:
        if entry.level >= LogLevel.ERROR:
            msg_text.stylize("#ff5f87")
        elif entry.level is LogLevel.WARN:
            msg_text.stylize("#ffd787")
        elif entry.level <= LogLevel.DEBUG and entry.level is not LogLevel.UNKNOWN:
            msg_text.stylize("#9e9e9e")
        else:
            msg_text.stylize("#d0d0d0")
    line.append_text(msg_text)
    return line


def format_plain_log_entry(entry: LogEntry, tz: tzinfo) -> str:
    """Plain-text rendering suitable for clipboard copy and file export."""
    ts = entry.timestamp.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S") if entry.timestamp else "-"
    from servo.parsers import strip_ansi

    payload = (
        strip_leading_level_prefix(entry.message)
        if entry.level is not LogLevel.UNKNOWN
        else entry.message
    )
    return f"{ts} [{entry.level.short_label}] {strip_ansi(payload)}"
