"""Capability flags declared by ServiceController implementations."""

from __future__ import annotations

from enum import Flag, auto


class ControllerCapability(Flag):
    """Capabilities that a service controller backend supports."""

    NONE = 0

    # Standard lifecycle actions
    START = auto()
    STOP = auto()
    RESTART = auto()
    RELOAD = auto()

    # Log capabilities
    FOLLOW_LOGS = auto()
    LEVEL_FILTER = auto()
    SINCE_FILTER = auto()
    CURRENT_RUN_LOGS = auto()

    # Configuration and unit management
    VIEW_CONFIG = auto()
    EDIT_CONFIG = auto()
    ENABLE_DISABLE = auto()
    DAEMON_RELOAD = auto()
    RESET_FAILED = auto()

    # Runtime telemetry
    METRICS_MEMORY = auto()
    METRICS_CPU = auto()
    RESTART_COUNT = auto()
