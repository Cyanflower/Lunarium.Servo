"""Default heuristic log parser with ANSI-safe severity extraction."""

from __future__ import annotations

import re

from servo.models import LogEntry, LogLevel

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

_BRACKET_LEVEL_RE = re.compile(
    r"\[(?P<level>TRC|DBG|INF|WRN|ERR|FTL|TRACE|DEBUG|INFO|WARN|WARNING|ERROR|FATAL|CRITICAL)\]",
    re.IGNORECASE,
)

_KV_LEVEL_RE = re.compile(
    r"\b(?:level|lvl)\s*=\s*['\"]?(?P<level>trace|debug|info|warn|warning|error|fatal|critical)['\"]?\b",
    re.IGNORECASE,
)

_PREFIX_LEVEL_RE = re.compile(
    r"^\s*(?:\d{4}[-/]\d{2}[-/]\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?\s+)?"
    r"(?P<level>TRACE|DEBUG|INFO|WARN|WARNING|ERROR|FATAL|CRITICAL)\b[:\s|-]",
    re.IGNORECASE,
)


def strip_ansi(text: str) -> str:
    """Remove ANSI SGR escape sequences for matching and plain-text export."""
    return _ANSI_ESCAPE_RE.sub("", text)


class DefaultLogParser:
    """Extracts log severity from common structured formats while preserving native severity."""

    name = "default"

    def parse(self, entry: LogEntry) -> LogEntry:
        clean = strip_ansi(entry.message)
        extracted = self._extract_level(clean)
        if extracted is not LogLevel.UNKNOWN:
            # Application stdout in journald is usually tagged INFO (priority 6);
            # trust explicit structured levels extracted from the payload.
            entry.level = extracted
        return entry

    @staticmethod
    def _extract_level(clean_message: str) -> LogLevel:
        for pattern in (_BRACKET_LEVEL_RE, _KV_LEVEL_RE, _PREFIX_LEVEL_RE):
            match = pattern.search(clean_message)
            if match is not None:
                level = LogLevel.from_name(match.group("level"))
                if level is not LogLevel.UNKNOWN:
                    return level
        return LogLevel.UNKNOWN
