"""Crash-loop detection over rolling service restart snapshots."""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass

from servo.models import ServiceRef, ServiceSummary


@dataclass(frozen=True, slots=True)
class CrashLoopInfo:
    """Crash-loop health assessment for a service."""

    is_crash_loop: bool = False
    recent_restarts: int = 0
    reason: str = ""


class CrashLoopDetector:
    """Tracks NRestarts deltas inside a sliding window to spot restart loops early."""

    def __init__(self, *, window_sec: float = 120.0, restart_threshold: int = 2) -> None:
        self._window_sec = window_sec
        self._restart_threshold = restart_threshold
        # Each deque holds (monotonic_ts, restarts_count)
        self._history: dict[ServiceRef, deque[tuple[float, int]]] = {}
        self._latest: dict[ServiceRef, CrashLoopInfo] = {}

    def observe(self, summary: ServiceSummary, *, now: float | None = None) -> CrashLoopInfo:
        ts = time.monotonic() if now is None else now
        raw_lower = summary.raw_status.lower()
        if (
            "auto-restart" in raw_lower
            or "start-limit" in raw_lower
            or "waiting restart" in raw_lower
            or raw_lower == "restarting"
        ):
            info = CrashLoopInfo(
                is_crash_loop=True,
                recent_restarts=summary.restarts or 0,
                reason=f"状态异常: {summary.raw_status}",
            )
            self._latest[summary.ref] = info
            return info

        if summary.restarts is None:
            info = CrashLoopInfo()
            self._latest[summary.ref] = info
            return info

        hist = self._history.setdefault(summary.ref, deque())
        # Reset baseline if NRestarts was reset (e.g. daemon restart or reset-failed)
        if hist and summary.restarts < hist[-1][1]:
            hist.clear()

        if not hist or hist[-1][1] != summary.restarts:
            hist.append((ts, summary.restarts))

        cutoff = ts - self._window_sec
        while len(hist) > 1 and hist[0][0] < cutoff:
            hist.popleft()

        delta = hist[-1][1] - hist[0][1] if len(hist) >= 2 else 0
        if delta >= self._restart_threshold:
            info = CrashLoopInfo(
                is_crash_loop=True,
                recent_restarts=delta,
                reason=f"{int(self._window_sec)}s 内连续重启 +{delta} 次",
            )
        else:
            info = CrashLoopInfo(is_crash_loop=False, recent_restarts=delta)

        self._latest[summary.ref] = info
        return info

    def get(self, ref: ServiceRef) -> CrashLoopInfo:
        return self._latest.get(ref, CrashLoopInfo())
