"""Action definitions and execution result models."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class ActionScope(StrEnum):
    """Whether an action targets a specific service or an entire controller."""

    SERVICE = "service"
    CONTROLLER = "controller"


class DangerLevel(StrEnum):
    """Safety confirmation tier for executing an action."""

    SAFE = "safe"
    CONFIRM = "confirm"
    STRICT = "strict"


@dataclass(frozen=True, slots=True)
class ActionDef:
    """Declarative action exposed by a controller to the UI and Command Palette."""

    id: str
    label: str
    scope: ActionScope
    danger: DangerLevel
    shortcut: str | None = None
    description: str = ""
    mutating: bool = True


@dataclass(slots=True)
class ActionResult:
    """Outcome of executing an action against a controller."""

    ok: bool
    message: str
    exit_code: int = 0
    duration_sec: float = 0.0
    stdout: str = ""
    stderr: str = ""
