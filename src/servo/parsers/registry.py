"""Registry for built-in and config-defined log parsers."""

from __future__ import annotations

from servo.interfaces import LogParser
from servo.parsers.default import DefaultLogParser
from servo.parsers.regex import RegexLogParser


class LogParserRegistry:
    """Stores named LogParser instances with 'default' always available."""

    def __init__(self) -> None:
        self._parsers: dict[str, LogParser] = {"default": DefaultLogParser()}

    def register(self, parser: LogParser) -> None:
        self._parsers[parser.name] = parser

    def register_regex(
        self,
        name: str,
        pattern: str,
        *,
        level_map: dict[str, str] | None = None,
    ) -> None:
        self.register(RegexLogParser(name=name, pattern=pattern, level_map=level_map))

    def get(self, name: str | None) -> LogParser:
        if not name:
            return self._parsers["default"]
        return self._parsers.get(name, self._parsers["default"])

    @property
    def names(self) -> list[str]:
        return sorted(self._parsers.keys())
