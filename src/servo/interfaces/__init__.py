"""Abstract protocol definitions."""

from __future__ import annotations

from servo.interfaces.controller import ProbeResult, ServiceController
from servo.interfaces.log_parser import LogParser, LogSource

__all__ = ["LogParser", "LogSource", "ProbeResult", "ServiceController"]
