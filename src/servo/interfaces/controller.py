"""ServiceController protocol and probe result models."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from servo.models import (
    ActionDef,
    ActionResult,
    ConfigDocument,
    ControllerCapability,
    LogEntry,
    LogQuery,
    ServiceDetail,
    ServiceSummary,
)


@dataclass(frozen=True, slots=True)
class ProbeResult:
    """Result of checking whether a controller is usable on the current host."""

    available: bool
    detail: str = ""
    version: str = ""


@runtime_checkable
class ServiceController(Protocol):
    """Pluggable backend protocol for managing and observing services."""

    id: str
    type_name: str
    display_name: str
    capabilities: ControllerCapability
    read_only: bool

    async def probe(self) -> ProbeResult:
        """Check whether the controller runtime is reachable on this host."""
        ...

    async def list_services(self, *, include_all: bool = False) -> list[ServiceSummary]:
        """Return currently managed services (focus-filtered unless include_all=True)."""
        ...

    async def get_detail(self, service_name: str) -> ServiceDetail:
        """Fetch structured metadata and live state for a single service."""
        ...

    async def get_config(self, service_name: str) -> ConfigDocument | None:
        """Fetch the backing unit file or configuration text if supported."""
        ...

    def get_actions(self, service: ServiceSummary | None = None) -> list[ActionDef]:
        """Return standard and controller-specific actions applicable to the target."""
        ...

    async def execute_action(
        self,
        action_id: str,
        service_name: str | None = None,
        *,
        timeout_sec: float | None = None,
    ) -> ActionResult:
        """Execute a service-level or controller-level action."""
        ...

    async def fetch_logs(self, service_name: str, query: LogQuery) -> list[LogEntry]:
        """Fetch a bounded snapshot of historical logs."""
        ...

    def stream_logs(self, service_name: str, query: LogQuery) -> AsyncIterator[LogEntry]:
        """Yield historical + live log entries until cancelled."""
        ...

    async def close(self) -> None:
        """Release resources and terminate any active helper subprocesses."""
        ...
