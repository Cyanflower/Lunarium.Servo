"""Tests for default and regex log parsers + client-side filtering."""

from __future__ import annotations

from datetime import UTC, datetime

from servo.models import LogClientFilter, LogEntry, LogLevel
from servo.parsers import DefaultLogParser, LogParserRegistry, RegexLogParser


def _entry(msg: str, level: LogLevel = LogLevel.INFO) -> LogEntry:
    return LogEntry(timestamp=datetime.now(UTC), level=level, message=msg, raw=msg)


def test_default_parser_handles_ansi_bracket_levels() -> None:
    parser = DefaultLogParser()
    colored = "\x1b[31m[ERR]\x1b[0m Database timeout after 5s"
    parsed = parser.parse(_entry(colored, level=LogLevel.INFO))
    assert parsed.level is LogLevel.ERROR


def test_default_parser_handles_kv_and_prefix_levels() -> None:
    parser = DefaultLogParser()
    assert parser.parse(_entry("ts=123 level=warn msg=slow")).level is LogLevel.WARN
    assert (
        parser.parse(_entry("2026-12-18 17:00:00 FATAL: unrecoverable panic")).level
        is LogLevel.FATAL
    )


def test_regex_parser_with_custom_level_map() -> None:
    parser = RegexLogParser(
        name="custom",
        pattern=r"\((?P<level>W|E|I)\)",
        level_map={"W": "WARN", "E": "ERROR", "I": "INFO"},
    )
    assert parser.parse(_entry("(E) Boom")).level is LogLevel.ERROR
    assert parser.parse(_entry("(W) Careful")).level is LogLevel.WARN
    # Unmatched keeps original level
    assert parser.parse(_entry("plain line", level=LogLevel.DEBUG)).level is LogLevel.DEBUG


def test_registry_falls_back_to_default() -> None:
    reg = LogParserRegistry()
    assert reg.get(None).name == "default"
    assert reg.get("nonexistent").name == "default"


def test_client_filter_search_exclude_level_and_invalid_regex() -> None:
    e_info = _entry("[INF] gateway heartbeat ok", LogLevel.INFO)
    e_err = _entry("[ERR] rpc timeout to datacenter", LogLevel.ERROR)

    flt = LogClientFilter(search="rpc", min_level=LogLevel.WARN).compile()
    assert flt.regex_error is None
    assert not flt.matches(e_info)
    assert flt.matches(e_err)

    excl = LogClientFilter(exclude="datacenter").compile()
    assert excl.matches(e_info)
    assert not excl.matches(e_err)

    bad = LogClientFilter(search="[unclosed", use_regex=True).compile()
    assert bad.regex_error is not None
    # Invalid regex degrades safely instead of raising
    assert bad.matches(e_info)


def test_strip_leading_level_prefix_deduplicates_plain_and_ansi() -> None:
    from servo.ui.formatters import strip_leading_level_prefix

    assert strip_leading_level_prefix("[INF] [Archive] ready") == "[Archive] ready"
    assert strip_leading_level_prefix("\x1b[33m[WRN]\x1b[0m slow query") == "slow query"
    assert strip_leading_level_prefix("plain message") == "plain message"
