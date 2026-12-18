"""Tests for async TaskRunner locking, dynamic timeouts, audit logging, and ready matching."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from servo.controllers.mock import MockController
from servo.core.audit import AuditLogger
from servo.core.config import ServiceOverlayConfig
from servo.core.task_runner import TaskAlreadyRunningError, TaskRunner, TaskState
from servo.models import (
    ActionDef,
    ActionScope,
    DangerLevel,
    LogEntry,
    LogLevel,
    ServiceRef,
    ServiceStatus,
    ServiceSummary,
)


async def test_task_runner_prevents_reentry_and_audits(tmp_path) -> None:
    audit = AuditLogger(tmp_path / "audit.jsonl")
    runner = TaskRunner(audit)
    ctrl = MockController(controller_id="mock", action_speed=20.0)
    ref = ServiceRef("mock", "lunariumbot-archive.service")
    action = ActionDef("restart", "Restart", ActionScope.SERVICE, DangerLevel.CONFIRM)
    summary = ServiceSummary(
        ref=ref,
        status=ServiceStatus.RUNNING,
        raw_status="active (running)",
        pid=100,
        stop_timeout_sec=150.0,
    )
    overlay = ServiceOverlayConfig(
        ref_key=ref.key,
        alias="Archive",
        ready_pattern="Bot 已就绪",
    )

    task = runner.start_action(ctrl, action, ref=ref, summary=summary, overlay=overlay)
    assert task.timeout_sec == 180.0

    with pytest.raises(TaskAlreadyRunningError):
        runner.start_action(ctrl, action, ref=ref, summary=summary, overlay=overlay)

    done = await runner.wait("mock", ref)
    assert done is not None
    assert done.state is TaskState.SUCCEEDED

    # Audit record written
    records = audit.read_recent()
    assert len(records) == 1
    assert records[0].action_id == "restart"
    assert records[0].ok is True

    # Historical log before action start should NOT trigger ready_matched
    old_log = LogEntry(
        timestamp=task.started_at - timedelta(seconds=10),
        level=LogLevel.INFO,
        message="[INF] 🎉 Bot 已就绪",
        raw="",
    )
    assert runner.observe_log_entry(ref, old_log) is None

    # Fresh log after action start SHOULD trigger ready_matched once
    fresh_log = LogEntry(
        timestamp=datetime.now(UTC) + timedelta(seconds=1),
        level=LogLevel.INFO,
        message="\x1b[32m[INF]\x1b[0m 🎉 Bot 已就绪",
        raw="",
    )
    assert runner.observe_log_entry(ref, fresh_log) is done
    assert runner.observe_log_entry(ref, fresh_log) is None
