"""Unit and streaming tests for PM2Controller without requiring a live PM2 daemon."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from servo.controllers import ControllerRegistry, PM2Controller
from servo.controllers.pm2 import (
    compute_since_cutoff,
    extract_json_array,
    map_pm2_status,
    parse_log_line_timestamp,
    parse_pm2_uptime_ms,
    read_file_tail_lines,
)
from servo.core.config import ControllerConfig
from servo.core.health import CrashLoopDetector
from servo.interfaces import ServiceController
from servo.models import (
    ControllerCapability,
    LogLevel,
    LogQuery,
    LogTimeRange,
    ServiceRef,
    ServiceStatus,
    ServiceSummary,
)


def _sample_proc(
    *,
    pm_id: int,
    name: str,
    status: str = "online",
    pid: int = 1000,
    memory: int = 100 * 1024 * 1024,
    cpu: float = 1.5,
    restarts: int = 0,
    unstable_restarts: int = 0,
    namespace: str = "default",
    exec_mode: str = "fork_mode",
    pm_uptime: int = 1_766_045_554_000,
    kill_timeout: int = 5000,
    out_log: str = "/tmp/out.log",
    err_log: str = "/tmp/err.log",
    extra_env: dict | None = None,
) -> dict:
    pm2_env = {
        "name": name,
        "namespace": namespace,
        "status": status,
        "exec_mode": exec_mode,
        "instances": 1 if exec_mode == "fork_mode" else 2,
        "pm_exec_path": f"/srv/{name}/server.js",
        "pm_cwd": f"/srv/{name}",
        "exec_interpreter": "node",
        "node_version": "22.12.0",
        "restart_time": restarts,
        "unstable_restarts": unstable_restarts,
        "pm_uptime": pm_uptime,
        "kill_timeout": kill_timeout,
        "pm_out_log_path": out_log,
        "pm_err_log_path": err_log,
        "env": {
            "DATABASE_URL": "postgres://secret:pass@db/prod",
            "API_KEY": "sk-super-secret",
        },
        "JWT_SECRET": "top-secret-jwt",
    }
    if extra_env:
        pm2_env.update(extra_env)
    return {
        "pm_id": pm_id,
        "name": name,
        "pid": pid,
        "monit": {"memory": memory, "cpu": cpu},
        "pm2_env": pm2_env,
    }


def test_extract_json_array_variants() -> None:
    clean = json.dumps([{"pm_id": 0, "name": "api"}])
    assert extract_json_array(clean) == [{"pm_id": 0, "name": "api"}]

    banner_wrapped = (
        "\x1b[32m[PM2]\x1b[0m Spawning PM2 daemon with pm2_home=/home/user/.pm2\n"
        "[PM2] PM2 Successfully daemonized\n"
        + clean
        + "\n>>> In-memory PM2 is out-of-date\n"
    )
    assert extract_json_array(banner_wrapped) == [{"pm_id": 0, "name": "api"}]
    assert extract_json_array("[]") == []

    with pytest.raises(RuntimeError, match="JSON"):
        extract_json_array("[PM2] something went wrong")


def test_map_pm2_status_and_uptime() -> None:
    assert map_pm2_status("online") == (ServiceStatus.RUNNING, "online")
    assert map_pm2_status("launching") == (ServiceStatus.STARTING, "launching")
    assert map_pm2_status("stopping") == (ServiceStatus.STOPPING, "stopping")
    assert map_pm2_status("stopped") == (ServiceStatus.STOPPED, "stopped")
    assert map_pm2_status("one-launch-status") == (ServiceStatus.STOPPED, "one-launch-status")
    assert map_pm2_status("errored") == (ServiceStatus.FAILED, "errored")
    assert map_pm2_status("waiting restart") == (ServiceStatus.DEGRADED, "waiting restart")
    assert map_pm2_status("mystery")[0] is ServiceStatus.UNKNOWN

    dt = parse_pm2_uptime_ms(1_766_045_554_000)
    assert dt is not None
    assert int(dt.timestamp()) == 1_766_045_554
    assert parse_pm2_uptime_ms(0) is None
    assert parse_pm2_uptime_ms(None) is None
    assert parse_pm2_uptime_ms(True) is None


def test_parse_log_line_timestamp() -> None:
    ts, msg = parse_log_line_timestamp("2026-12-24T05:00:00.123Z: Server ready")
    assert ts is not None
    assert ts.tzinfo == UTC
    assert ts.year == 2026
    assert msg == "Server ready"

    ts_naive, msg_naive = parse_log_line_timestamp("2026-12-24 13:00:00 hello world")
    assert ts_naive is not None
    assert msg_naive == "hello world"

    ts_none, msg_plain = parse_log_line_timestamp("plain log line without date")
    assert ts_none is None
    assert msg_plain == "plain log line without date"


async def test_list_services_cluster_aggregation_and_filtering(monkeypatch) -> None:
    procs = [
        _sample_proc(
            pm_id=0,
            name="api",
            status="online",
            pid=2001,
            memory=100,
            cpu=2.5,
            restarts=1,
            exec_mode="cluster_mode",
            pm_uptime=1_766_045_600_000,
            kill_timeout=5000,
        ),
        _sample_proc(
            pm_id=1,
            name="api",
            status="online",
            pid=2002,
            memory=150,
            cpu=3.0,
            restarts=2,
            exec_mode="cluster_mode",
            pm_uptime=1_766_045_500_000,
            kill_timeout=8000,
        ),
        _sample_proc(
            pm_id=2,
            name="worker",
            status="errored",
            pid=0,
            memory=0,
            cpu=0.0,
            restarts=5,
            namespace="jobs",
        ),
        _sample_proc(
            pm_id=3,
            name="half-up",
            status="online",
            pid=3001,
            exec_mode="cluster_mode",
        ),
        _sample_proc(
            pm_id=4,
            name="half-up",
            status="errored",
            pid=0,
            exec_mode="cluster_mode",
        ),
    ]

    ctrl = PM2Controller(
        controller_id="pm2",
        focus_patterns=["api*", "half-*"],
        default_focus_only=True,
        group_clusters=True,
    )

    async def fake_run(args: list[str], *, timeout_sec: float = 15.0):
        return 0, json.dumps(procs), "", 0.01

    monkeypatch.setattr(ctrl, "_run_cmd", fake_run)

    focused = await ctrl.list_services(include_all=False)
    assert [s.ref.name for s in focused] == ["api", "half-up"]
    api = focused[0]
    assert api.status is ServiceStatus.RUNNING
    assert api.raw_status == "online (2/2)"
    assert api.memory_bytes == 250
    assert api.cpu_percent == pytest.approx(5.5)
    assert api.restarts == 3
    assert api.pid == 2001
    assert api.stop_timeout_sec == 8.0
    assert api.started_at is not None
    assert int(api.started_at.timestamp()) == 1_766_045_500

    half = focused[1]
    assert half.status is ServiceStatus.DEGRADED
    assert half.raw_status == "degraded (1/2)"

    all_svcs = await ctrl.list_services(include_all=True)
    assert [s.ref.name for s in all_svcs] == ["api", "worker", "half-up"]
    assert all_svcs[1].status is ServiceStatus.FAILED

    # Namespace filter
    ns_ctrl = PM2Controller(controller_id="pm2-jobs", namespace="jobs", default_focus_only=False)
    monkeypatch.setattr(ns_ctrl, "_run_cmd", fake_run)
    ns_svcs = await ns_ctrl.list_services(include_all=True)
    assert [s.ref.name for s in ns_svcs] == ["worker"]

    # Ungrouped mode produces unique name#pm_id refs
    ungrouped = PM2Controller(
        controller_id="pm2-flat",
        group_clusters=False,
        focus_patterns=["api"],
        default_focus_only=True,
    )
    monkeypatch.setattr(ungrouped, "_run_cmd", fake_run)
    flat_svcs = await ungrouped.list_services(include_all=False)
    assert [s.ref.name for s in flat_svcs] == ["api#0", "api#1"]


async def test_get_detail_and_sanitized_config_never_leak_secrets(monkeypatch) -> None:
    procs = [
        _sample_proc(pm_id=0, name="api", exec_mode="cluster_mode", unstable_restarts=2),
        _sample_proc(pm_id=1, name="api", exec_mode="cluster_mode", unstable_restarts=1),
    ]
    ctrl = PM2Controller(controller_id="pm2", group_clusters=True)

    async def fake_run(args: list[str], *, timeout_sec: float = 15.0):
        return 0, json.dumps(procs), "", 0.01

    monkeypatch.setattr(ctrl, "_run_cmd", fake_run)

    detail = await ctrl.get_detail("api")
    props = dict(detail.properties)
    assert props["ExecMode"] == "cluster_mode"
    assert props["Instances"] == "2 (2 online)"
    assert props["Script"] == "/srv/api/server.js"
    assert props["OutLog"] == "/tmp/out.log"
    assert props["ErrLog"] == "/tmp/err.log"
    assert "unstable: 3" in props["Restarts"]

    doc = await ctrl.get_config("api")
    assert doc is not None
    assert doc.syntax == "json"
    assert doc.editable is False
    parsed = json.loads(doc.content)
    assert parsed["name"] == "api"
    assert parsed["pm_ids"] == [0, 1]
    assert "env" not in parsed
    for forbidden in ("DATABASE_URL", "postgres://secret", "API_KEY", "sk-super-secret", "JWT_SECRET", "top-secret-jwt"):
        assert forbidden not in doc.content


async def test_actions_and_execute_action_target_resolution(monkeypatch) -> None:
    calls: list[list[str]] = []

    async def fake_run(args: list[str], *, timeout_sec: float = 15.0):
        calls.append(args)
        return 0, "┌─── PM2 huge ASCII table ───┐\n│ api │ online │\n└───┘", "", 0.12

    ctrl = PM2Controller(controller_id="pm2", pm2_bin="/usr/bin/pm2", group_clusters=True)
    monkeypatch.setattr(ctrl, "_run_cmd", fake_run)

    ctrl_actions = {a.id for a in ctrl.get_actions(None)}
    assert ctrl_actions == {"save", "resurrect"}

    svc = ServiceSummary(
        ref=ServiceRef("pm2", "api"),
        status=ServiceStatus.RUNNING,
        raw_status="online",
    )
    svc_actions = {a.id for a in ctrl.get_actions(svc)}
    assert svc_actions == {
        "save",
        "resurrect",
        "restart",
        "start",
        "stop",
        "reload",
        "flush-logs",
        "reset-restarts",
    }

    res_save = await ctrl.execute_action("save")
    assert res_save.ok
    assert "ASCII table" not in res_save.message
    assert calls[-1] == ["/usr/bin/pm2", "save"]

    for action_id, expected_cmd in (
        ("restart", ["restart", "api"]),
        ("reload", ["reload", "api"]),
        ("flush-logs", ["flush", "api"]),
        ("reset-restarts", ["reset", "api"]),
    ):
        res = await ctrl.execute_action(action_id, "api")
        assert res.ok
        assert calls[-1] == ["/usr/bin/pm2", *expected_cmd]

    # Ungrouped targets use numeric pm_id
    flat_ctrl = PM2Controller(controller_id="pm2", pm2_bin="pm2", group_clusters=False)
    monkeypatch.setattr(flat_ctrl, "_run_cmd", fake_run)
    res_flat = await flat_ctrl.execute_action("stop", "api#7")
    assert res_flat.ok
    assert calls[-1] == ["pm2", "stop", "7"]

    # Read-only blocks mutations
    ro_ctrl = PM2Controller(controller_id="pm2-ro", read_only=True)
    ro_res = await ro_ctrl.execute_action("restart", "api")
    assert not ro_res.ok
    assert "只读" in ro_res.message


async def test_fetch_logs_merged_dedupe_and_since_filter(tmp_path: Path, monkeypatch) -> None:
    now = datetime.now(UTC)
    old_ts = (now - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    recent_ts = (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")

    out_file = tmp_path / "app-out.log"
    err_file = tmp_path / "app-err.log"
    out_file.write_text(
        f"{old_ts} old stdout line\n{recent_ts} recent stdout\nuntimestamped heartbeat\n",
        encoding="utf-8",
    )
    err_file.write_text(
        f"{recent_ts} boom error\n",
        encoding="utf-8",
    )

    procs = [
        _sample_proc(pm_id=0, name="api", out_log=str(out_file), err_log=str(err_file)),
    ]
    ctrl = PM2Controller(controller_id="pm2")

    async def fake_run(args: list[str], *, timeout_sec: float = 15.0):
        return 0, json.dumps(procs), "", 0.01

    monkeypatch.setattr(ctrl, "_run_cmd", fake_run)

    entries_1h = await ctrl.fetch_logs("api", LogQuery(lines=50, time_range=LogTimeRange.HOUR_1))
    messages = [e.message for e in entries_1h]
    assert "old stdout line" not in messages
    assert "recent stdout" in messages
    assert "boom error" in messages
    assert "untimestamped heartbeat" in messages
    err_entry = next(e for e in entries_1h if e.message == "boom error")
    assert err_entry.level is LogLevel.ERROR
    assert err_entry.source == "stderr"

    # Merged logs (out == err) must not duplicate lines
    merged_procs = [
        _sample_proc(pm_id=0, name="merged", out_log=str(out_file), err_log=str(out_file)),
    ]

    async def fake_run_merged(args: list[str], *, timeout_sec: float = 15.0):
        return 0, json.dumps(merged_procs), "", 0.01

    monkeypatch.setattr(ctrl, "_run_cmd", fake_run_merged)
    merged = await ctrl.fetch_logs("merged", LogQuery(lines=50, time_range=LogTimeRange.ALL))
    assert len(merged) == 3
    assert all(e.source == "stdout" for e in merged)

    # Tail bound helper
    assert len(read_file_tail_lines(out_file, 2)) == 2
    assert compute_since_cutoff(LogTimeRange.ALL) is None
    assert compute_since_cutoff(LogTimeRange.CURRENT_RUN) is None


async def test_stream_logs_partial_truncate_and_rotate(tmp_path: Path, monkeypatch) -> None:
    log_file = tmp_path / "live.log"
    log_file.write_text("initial line\n", encoding="utf-8")

    procs = [_sample_proc(pm_id=0, name="live", out_log=str(log_file), err_log=str(tmp_path / "missing-err.log"))]
    ctrl = PM2Controller(controller_id="pm2", poll_interval_sec=0.05)

    async def fake_run(args: list[str], *, timeout_sec: float = 15.0):
        return 0, json.dumps(procs), "", 0.01

    monkeypatch.setattr(ctrl, "_run_cmd", fake_run)

    stream = ctrl.stream_logs("live", LogQuery(lines=10, time_range=LogTimeRange.ALL))
    first = await asyncio.wait_for(anext(stream), timeout=1.0)
    assert first.message == "initial line"

    # Partial write must not emit until newline arrives
    with log_file.open("ab") as fh:
        fh.write(b"half ")
    await asyncio.sleep(0.08)
    with log_file.open("ab") as fh:
        fh.write(b"finished\n")
    second = await asyncio.wait_for(anext(stream), timeout=1.0)
    assert second.message == "half finished"

    # Truncation (`pm2 flush`) resets offset to 0
    log_file.write_text("after flush\n", encoding="utf-8")
    third = await asyncio.wait_for(anext(stream), timeout=1.0)
    assert third.message == "after flush"

    # Rotation (new inode via atomic replace) resets offset to 0
    rotated_tmp = tmp_path / "live.log.new"
    rotated_tmp.write_text("after rotate\n", encoding="utf-8")
    rotated_tmp.replace(log_file)
    fourth = await asyncio.wait_for(anext(stream), timeout=1.0)
    assert fourth.message == "after rotate"

    await stream.aclose()


def test_registry_protocol_and_waiting_restart_crash_loop() -> None:
    reg = ControllerRegistry(load_entry_points=False)
    assert "pm2" in reg.types
    ctrl = reg.create(
        ControllerConfig(
            id="pm2",
            type="pm2",
            options={"pm2_home": "~/.pm2", "namespace": "prod", "group_clusters": False},
        )
    )
    assert isinstance(ctrl, ServiceController)
    assert isinstance(ctrl, PM2Controller)
    assert ctrl.namespace == "prod"
    assert ctrl.group_clusters is False
    assert ControllerCapability.CURRENT_RUN_LOGS not in ctrl.capabilities
    assert ControllerCapability.METRICS_CPU in ctrl.capabilities
    assert ControllerCapability.RELOAD in ctrl.capabilities

    detector = CrashLoopDetector()
    summary = ServiceSummary(
        ref=ServiceRef("pm2", "flapping-app"),
        status=ServiceStatus.DEGRADED,
        raw_status="waiting restart",
        restarts=3,
    )
    info = detector.observe(summary)
    assert info.is_crash_loop is True
    assert "waiting restart" in info.reason
