"""Log parser and extensible log source protocols."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol, runtime_checkable

from servo.models import LogEntry, LogQuery


@runtime_checkable
class LogParser(Protocol):
    """Transforms raw backend log entries (extracting severity, stripping noise, etc.)."""

    name: str

    def parse(self, entry: LogEntry) -> LogEntry:
        """Return an enriched LogEntry without mutating external state."""
        ...


@runtime_checkable
class LogSource(Protocol):
    """V2 extension point for additional log sources (e.g. rolling files in Logs/)."""

    id: str
    label: str

    async def fetch(self, query: LogQuery) -> list[LogEntry]: ...

    def stream(self, query: LogQuery) -> AsyncIterator[LogEntry]: ...

    async def close(self) -> None: ...
