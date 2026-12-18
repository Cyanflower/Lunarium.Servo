"""Tests for three-tier SafetyGuard and sliding-window CrashLoopDetector."""

from __future__ import annotations

from servo.core.config import ProtectionLevel, ServiceOverlayConfig
from servo.core.health import CrashLoopDetector
from servo.core.safety import SafetyGuard
from servo.models import (
    ActionDef,
    ActionScope,
    DangerLevel,
    ServiceRef,
    ServiceStatus,
    ServiceSummary,
)


def test_safety_guard_policies() -> None:
    guard = SafetyGuard()
    restart = ActionDef(
        id="restart",
        label="Restart",
        scope=ActionScope.SERVICE,
        danger=DangerLevel.CONFIRM,
    )
    strict_overlay = ServiceOverlayConfig(
        ref_key="u:db.service",
        alias="Database",
        protection=ProtectionLevel.STRICT,
    )
    ro_overlay = ServiceOverlayConfig(
        ref_key="u:ro.service",
        protection=ProtectionLevel.READONLY,
    )

    # Read-only controller blocks mutation
    dec_ctrl_ro = guard.evaluate(restart, controller_read_only=True, service_name="x")
    assert not dec_ctrl_ro.allowed

    # Service readonly blocks mutation
    dec_svc_ro = guard.evaluate(
        restart, controller_read_only=False, service_name="ro.service", overlay=ro_overlay
    )
    assert not dec_svc_ro.allowed

    # Strict service elevates CONFIRM -> STRICT and requires alias token
    dec_strict = guard.evaluate(
        restart, controller_read_only=False, service_name="db.service", overlay=strict_overlay
    )
    assert dec_strict.allowed
    assert dec_strict.danger is DangerLevel.STRICT
    assert dec_strict.confirm_token == "Database"


def test_crash_loop_detector_window_and_auto_restart() -> None:
    detector = CrashLoopDetector(window_sec=60.0, restart_threshold=2)
    ref = ServiceRef("user-systemd", "lunariumbot-archive.service")

    def _mk(restarts: int, raw: str = "active (running)") -> ServiceSummary:
        return ServiceSummary(
            ref=ref,
            status=ServiceStatus.RUNNING,
            raw_status=raw,
            restarts=restarts,
        )

    assert not detector.observe(_mk(0), now=100.0).is_crash_loop
    assert not detector.observe(_mk(1), now=110.0).is_crash_loop
    hit = detector.observe(_mk(2), now=125.0)
    assert hit.is_crash_loop
    assert hit.recent_restarts == 2

    # Immediate trigger on systemd auto-restart substate
    auto_hit = detector.observe(_mk(0, raw="activating (auto-restart)"), now=200.0)
    assert auto_hit.is_crash_loop
