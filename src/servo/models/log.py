"""Log entry, query, and client-side filtering models."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from enum import IntEnum, StrEnum

_LEVEL_ALIASES: dict[str, str] = {
    "TRC": "TRACE",
    "TRACE": "TRACE",
    "VRB": "TRACE",
    "VERBOSE": "TRACE",
    "DBG": "DEBUG",
    "DEBUG": "DEBUG",
    "INF": "INFO",
    "INFO": "INFO",
    "INFORMATION": "INFO",
    "NOTICE": "INFO",
    "WRN": "WARN",
    "WARN": "WARN",
    "WARNING": "WARN",
    "ERR": "ERROR",
    "ERROR": "ERROR",
    "FTL": "FATAL",
    "FATAL": "FATAL",
    "CRT": "FATAL",
    "CRIT": "FATAL",
    "CRITICAL": "FATAL",
    "ALERT": "FATAL",
    "EMERG": "FATAL",
}


class LogLevel(IntEnum):
    """Normalized severity ordering for log filtering and styling."""

    UNKNOWN = 0
    TRACE = 5
    DEBUG = 10
    INFO = 20
    WARN = 30
    ERROR = 40
    FATAL = 50

    @classmethod
    def from_name(cls, name: str) -> LogLevel:
        canonical = _LEVEL_ALIASES.get(name.strip().upper())
        if canonical is None:
            return cls.UNKNOWN
        return cls[canonical]

    @property
    def short_label(self) -> str:
        return {
            LogLevel.UNKNOWN: "---",
            LogLevel.TRACE: "TRC",
            LogLevel.DEBUG: "DBG",
            LogLevel.INFO: "INF",
            LogLevel.WARN: "WRN",
            LogLevel.ERROR: "ERR",
            LogLevel.FATAL: "FTL",
        }[self]


class LogTimeRange(StrEnum):
    """Backend query time window for fetching/streaming logs."""

    CURRENT_RUN = "current_run"
    MIN_15 = "15m"
    HOUR_1 = "1h"
    HOUR_6 = "6h"
    TODAY = "today"
    ALL = "all"

    @property
    def display_label(self) -> str:
        return {
            LogTimeRange.CURRENT_RUN: "本次启动",
            LogTimeRange.MIN_15: "15m",
            LogTimeRange.HOUR_1: "1h",
            LogTimeRange.HOUR_6: "6h",
            LogTimeRange.TODAY: "今天",
            LogTimeRange.ALL: "全部",
        }[self]

    def cycle(self, *, allow_current_run: bool = True) -> LogTimeRange:
        order = [
            LogTimeRange.CURRENT_RUN,
            LogTimeRange.MIN_15,
            LogTimeRange.HOUR_1,
            LogTimeRange.HOUR_6,
            LogTimeRange.TODAY,
            LogTimeRange.ALL,
        ]
        if not allow_current_run:
            order = [item for item in order if item is not LogTimeRange.CURRENT_RUN]
        try:
            idx = order.index(self)
        except ValueError:
            return order[0]
        return order[(idx + 1) % len(order)]


@dataclass(slots=True)
class LogEntry:
    """Single normalized log record produced by a controller and enriched by a parser."""

    timestamp: datetime | None
    level: LogLevel
    message: str
    raw: str
    source: str = ""
    pid: int | None = None
    invocation_id: str | None = None
    cursor: str | None = None


@dataclass(slots=True)
class LogQuery:
    """Parameters sent to the controller when loading or streaming logs."""

    lines: int = 300
    time_range: LogTimeRange = LogTimeRange.CURRENT_RUN
    invocation_id: str | None = None
    min_native_priority: int | None = None


@dataclass(slots=True)
class LogClientFilter:
    """Instant in-memory filter applied on top of buffered log entries."""

    search: str = ""
    use_regex: bool = False
    case_sensitive: bool = False
    exclude: str = ""
    min_level: LogLevel = LogLevel.UNKNOWN

    def compile(self) -> CompiledLogFilter:
        return CompiledLogFilter.from_filter(self)


@dataclass(slots=True)
class CompiledLogFilter:
    """Pre-compiled predicate for fast batch filtering of log buffers."""

    source: LogClientFilter
    search_regex: re.Pattern[str] | None
    exclude_regex: re.Pattern[str] | None
    regex_error: str | None = None

    @classmethod
    def from_filter(cls, flt: LogClientFilter) -> CompiledLogFilter:
        flags = 0 if flt.case_sensitive else re.IGNORECASE
        search_re: re.Pattern[str] | None = None
        exclude_re: re.Pattern[str] | None = None
        regex_error: str | None = None

        if flt.search:
            if flt.use_regex:
                try:
                    search_re = re.compile(flt.search, flags)
                except re.error as exc:
                    regex_error = f"search regex: {exc}"
            else:
                search_re = re.compile(re.escape(flt.search), flags)

        if flt.exclude:
            if flt.use_regex:
                try:
                    exclude_re = re.compile(flt.exclude, flags)
                except re.error as exc:
                    regex_error = f"exclude regex: {exc}" if regex_error is None else regex_error
            else:
                exclude_re = re.compile(re.escape(flt.exclude), flags)

        return cls(
            source=flt,
            search_regex=search_re,
            exclude_regex=exclude_re,
            regex_error=regex_error,
        )

    def matches(self, entry: LogEntry) -> bool:
        if self.source.min_level > LogLevel.UNKNOWN and entry.level < self.source.min_level:
            return False

        haystack = entry.message
        if self.search_regex is not None and not self.search_regex.search(haystack):
            return False
        return not (self.exclude_regex is not None and self.exclude_regex.search(haystack))
