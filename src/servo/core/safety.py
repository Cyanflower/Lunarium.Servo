"""Three-tier operational safety guardrails."""

from __future__ import annotations

from dataclasses import dataclass

from servo.core.config import ProtectionLevel, ServiceOverlayConfig
from servo.models import ActionDef, DangerLevel


@dataclass(frozen=True, slots=True)
class SafetyDecision:
    """Evaluated execution policy for a candidate action."""

    allowed: bool
    danger: DangerLevel
    reason: str = ""
    confirm_token: str = ""


class SafetyGuard:
    """Resolves action permission and confirmation tier based on controller and service policy."""

    def evaluate(
        self,
        action: ActionDef,
        *,
        controller_read_only: bool,
        service_name: str | None = None,
        overlay: ServiceOverlayConfig | None = None,
    ) -> SafetyDecision:
        if not action.mutating:
            return SafetyDecision(allowed=True, danger=DangerLevel.SAFE)

        if controller_read_only:
            return SafetyDecision(
                allowed=False,
                danger=action.danger,
                reason="该控制器处于只读模式，禁止执行变更操作",
            )

        protection = overlay.protection if overlay is not None else ProtectionLevel.NORMAL
        if protection is ProtectionLevel.READONLY:
            return SafetyDecision(
                allowed=False,
                danger=action.danger,
                reason="该服务已配置为只读保护 (protection=readonly)",
            )

        effective_danger = action.danger
        confirm_token = ""

        if protection is ProtectionLevel.STRICT and action.danger in {
            DangerLevel.CONFIRM,
            DangerLevel.STRICT,
        }:
            effective_danger = DangerLevel.STRICT

        if effective_danger is DangerLevel.STRICT:
            confirm_token = (
                overlay.alias
                if overlay is not None and overlay.alias
                else (service_name or action.id)
            )

        return SafetyDecision(
            allowed=True,
            danger=effective_danger,
            confirm_token=confirm_token,
        )
