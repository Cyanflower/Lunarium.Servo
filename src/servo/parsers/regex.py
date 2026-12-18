"""Config-driven regular expression log parser."""

from __future__ import annotations

import re

from servo.models import LogEntry, LogLevel
from servo.parsers.default import strip_ansi


class RegexLogParser:
    """Extracts severity using a user-supplied regex with a (?P<level>...) or first group."""

    def __init__(
        self,
        name: str,
        pattern: str,
        *,
        level_map: dict[str, str] | None = None,
        ignore_case: bool = True,
    ) -> None:
        self.name = name
        flags = re.IGNORECASE if ignore_case else 0
        try:
            self._regex = re.compile(pattern, flags)
        except re.error as exc:
            raise ValueError(f"Invalid regex for log parser {name!r}: {exc}") from exc
        self._level_map = {k.upper(): v for k, v in (level_map or {}).items()}

    def parse(self, entry: LogEntry) -> LogEntry:
        clean = strip_ansi(entry.message)
        match = self._regex.search(clean)
        if match is None:
            return entry

        raw_token: str | None = None
        if "level" in self._regex.groupindex:
            raw_token = match.group("level")
        elif match.groups():
            raw_token = match.group(1)

        if not raw_token:
            return entry

        mapped = self._level_map.get(raw_token.strip().upper(), raw_token)
        level = LogLevel.from_name(mapped)
        if level is not LogLevel.UNKNOWN:
            entry.level = level
        return entry
