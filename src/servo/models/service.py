"""Service domain models."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum


class ServiceStatus(StrEnum):
    """Normalized cross-controller service lifecycle state."""

    RUNNING = "running"
    STOPPED = "stopped"
    FAILED = "failed"
    STARTING = "starting"
    STOPPING = "stopping"
    RELOADING = "reloading"
    DEGRADED = "degraded"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ServiceRef:
    """Globally unique identifier of a service across all controllers."""

    controller_id: str
    name: str

    @property
    def key(self) -> str:
        return f"{self.controller_id}:{self.name}"

    @classmethod
    def parse(cls, key: str) -> ServiceRef:
        controller_id, sep, name = key.partition(":")
        if not sep or not controller_id or not name:
            raise ValueError(f"Invalid ServiceRef key (expected '<controller>:<name>'): {key!r}")
        return cls(controller_id=controller_id, name=name)


@dataclass(slots=True)
class ServiceSummary:
    """Lightweight service state used in lists and status headers."""

    ref: ServiceRef
    status: ServiceStatus
    raw_status: str
    description: str = ""
    pid: int | None = None
    started_at: datetime | None = None
    restarts: int | None = None
    memory_bytes: int | None = None
    cpu_percent: float | None = None
    enabled: bool | None = None
    invocation_id: str | None = None
    stop_timeout_sec: float | None = None
    load_state: str = ""


@dataclass(slots=True)
class ConfigDocument:
    """Readable/editable service definition file or configuration snapshot."""

    path: str
    content: str
    syntax: str = "ini"
    editable: bool = False


@dataclass(slots=True)
class ServiceDetail:
    """Expanded service inspection details for the Overview panel."""

    summary: ServiceSummary
    properties: list[tuple[str, str]] = field(default_factory=list)
    config_path: str | None = None
