"""Unit and dual-pipe streaming tests for ContainerController (Docker & Podman)."""

from __future__ import annotations

import asyncio
import json
import sys

import pytest

from servo.controllers import ContainerController, ControllerRegistry
from servo.controllers.container import (
    map_container_status,
    parse_container_timestamp,
    parse_human_bytes,
    parse_json_objects,
    parse_percent,
    parse_stats_map,
)
from servo.core.config import ControllerConfig
from servo.core.health import CrashLoopDetector
from servo.interfaces import ServiceController
from servo.models import (
    ControllerCapability,
    DangerLevel,
    LogLevel,
    LogQuery,
    LogTimeRange,
    ServiceRef,
    ServiceStatus,
    ServiceSummary,
)


def _sample_inspect(
    *,
    cid: str,
    name: str,
    image: str = "postgres:17",
    status: str = "running",
    pid: int = 1234,
    started_at: str = "2026-12-24T04:00:00.123456789Z",
    exit_code: int = 0,
    oom_killed: bool = False,
    paused: bool = False,
    restarting: bool = False,
    health: str | None = "healthy",
    restart_count: int = 1,
    restart_policy: str = "unless-stopped",
    stop_timeout: int | None = 30,
    labels: dict[str, str] | None = None,
) -> dict:
    state: dict = {
        "Status": status,
        "Running": status == "running",
        "Paused": paused,
        "Restarting": restarting,
        "OOMKilled": oom_killed,
        "ExitCode": exit_code,
        "Pid": pid,
        "StartedAt": started_at,
    }
    if health is not None:
        state["Health"] = {"Status": health}

    return {
        "Id": cid,
        "Name": f"/{name}",
        "ImageName": image,
        "Created": "2026-12-20T01:00:00.000000000Z",
        "RestartCount": restart_count,
        "State": state,
        "Config": {
            "Image": image,
            "Entrypoint": ["docker-entrypoint.sh"],
            "Cmd": ["postgres"],
            "WorkingDir": "/var/lib/postgresql",
            "User": "postgres",
            "StopSignal": "SIGINT",
            "StopTimeout": stop_timeout,
            "Env": [
                "POSTGRES_PASSWORD=supersecret",
                "API_KEY=sk-123",
                "PGDATA=/var/lib/postgresql/data",
            ],
            "Labels": labels
            or {
                "com.docker.compose.project": "lunarium",
                "app.secret_token": "xyz",
                "app.tier": "db",
            },
        },
        "HostConfig": {
            "RestartPolicy": {"Name": restart_policy, "MaximumRetryCount": 0},
        },
        "NetworkSettings": {
            "Ports": {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "5432"}]},
            "Networks": {"lunarium_net": {"IPAddress": "10.89.0.2"}},
        },
        "Mounts": [
            {
                "Type": "volume",
                "Source": "/data/pg",
                "Destination": "/var/lib/postgresql/data",
                "RW": True,
            }
        ],
    }


def test_parse_json_objects_array_and_ndjson() -> None:
    assert parse_json_objects("") == []
    assert parse_json_objects('[{"ID":"1"},{"ID":"2"}]') == [{"ID": "1"}, {"ID": "2"}]
    assert parse_json_objects('{"ID":"a"}\n{"ID":"b"}\n') == [{"ID": "a"}, {"ID": "b"}]
    with pytest.raises(RuntimeError, match="JSON"):
        parse_json_objects("not valid json")


def test_parse_container_timestamp_nanoseconds_and_zero() -> None:
    dt = parse_container_timestamp("2026-12-24T05:12:34.123456789Z")
    assert dt is not None
    assert dt.year == 2026
    assert dt.microsecond == 123456
    assert parse_container_timestamp("0001-01-01T00:00:00Z") is None
    assert parse_container_timestamp("") is None

    dt_offset = parse_container_timestamp("2026-12-24T13:12:34.5+08:00")
    assert dt_offset is not None
    assert dt_offset.hour == 5


def test_parse_human_bytes_percent_and_stats_map() -> None:
    assert parse_human_bytes("186.4MiB / 3.85GiB") == int(186.4 * 1024**2)
    assert parse_human_bytes("133.6MB / 4GB") == int(133.6 * 1000**2)
    assert parse_human_bytes("--") is None
    assert parse_percent("1.42%") == pytest.approx(1.42)
    assert parse_percent(0.85) == pytest.approx(0.85)
    assert parse_percent("--") is None

    docker_stats = '{"ID":"abcdef1234567890","Name":"api","MemUsage":"100MiB / 1GiB","CPUPerc":"2.50%"}\n'
    dmap = parse_stats_map(docker_stats)
    assert dmap["api"] == (100 * 1024**2, 2.5)
    assert dmap["abcdef123456"] == (100 * 1024**2, 2.5)

    podman_stats = json.dumps(
        [{"id": "fedcba9876543210", "name": "pg", "mem_usage": "200MB / 4GB", "cpu_percent": "0.85%"}]
    )
    pmap = parse_stats_map(podman_stats)
    assert pmap["pg"] == (200 * 1000**2, 0.85)
    assert pmap["fedcba987654"] == (200 * 1000**2, 0.85)


def test_map_container_status_variants() -> None:
    assert map_container_status({"Status": "running"}) == (ServiceStatus.RUNNING, "running")
    assert map_container_status({"Status": "running", "Health": {"Status": "healthy"}}) == (
        ServiceStatus.RUNNING,
        "running (healthy)",
    )
    assert map_container_status({"Status": "running", "Health": {"Status": "unhealthy"}}) == (
        ServiceStatus.DEGRADED,
        "running (unhealthy)",
    )
    assert map_container_status({"Status": "running", "Health": {"Status": "starting"}}) == (
        ServiceStatus.STARTING,
        "running (starting)",
    )
    assert map_container_status({"Status": "restarting"}) == (ServiceStatus.DEGRADED, "restarting")
    assert map_container_status({"Status": "paused"}) == (ServiceStatus.DEGRADED, "paused")
    assert map_container_status({"Status": "created"}) == (ServiceStatus.STOPPED, "created")
    assert map_container_status({"Status": "dead"}) == (ServiceStatus.FAILED, "dead")
    assert map_container_status({"Status": "exited", "ExitCode": 0}) == (
        ServiceStatus.STOPPED,
        "exited (0)",
    )
    assert map_container_status({"Status": "exited", "ExitCode": 137}) == (
        ServiceStatus.FAILED,
        "exited (137)",
    )
    assert map_container_status({"Status": "exited", "ExitCode": 137, "OOMKilled": True}) == (
        ServiceStatus.FAILED,
        "exited (OOMKilled)",
    )


async def test_docker_list_services_filtering_stats_cache_and_degradation(monkeypatch) -> None:
    stats_calls = 0
    stats_should_fail = False
    cid1 = "111111111111aaaa"
    cid2 = "222222222222bbbb"

    ps_ndjson = "\n".join(
        [
            json.dumps({"ID": cid1, "Names": "/api-web", "Labels": "com.docker.compose.project=lunarium,env=prod"}),
            json.dumps({"ID": cid2, "Names": "old-job", "Labels": "com.docker.compose.project=other"}),
        ]
    )
    inspect_payload = json.dumps([_sample_inspect(cid=cid1, name="api-web", status="running", pid=4200)])

    async def fake_run(args: list[str], *, timeout_sec: float = 15.0):
        nonlocal stats_calls
        if args[1] == "ps":
            return 0, ps_ndjson, "", 0.01
        if args[1] == "inspect":
            return 0, inspect_payload, "", 0.01
        if args[1] == "stats":
            stats_calls += 1
            if stats_should_fail:
                return 1, "", "stats unavailable", 0.01
            line = json.dumps({"ID": cid1, "Name": "api-web", "MemUsage": "64MiB / 1GiB", "CPUPerc": "3.2%"})
            return 0, line, "", 0.01
        return 1, "", "unexpected", 0.01

    ctrl = ContainerController(
        controller_id="docker",
        engine="docker",
        compose_project="lunarium",
        focus_patterns=["api-*"],
        default_focus_only=True,
        stats_ttl_sec=60.0,
    )
    monkeypatch.setattr(ctrl, "_run_cmd", fake_run)

    first = await ctrl.list_services(include_all=False)
    assert len(first) == 1
    svc = first[0]
    assert svc.ref.name == "api-web"
    assert svc.status is ServiceStatus.RUNNING
    assert svc.raw_status == "running (healthy)"
    assert svc.pid == 4200
    assert svc.memory_bytes == 64 * 1024**2
    assert svc.cpu_percent == pytest.approx(3.2)
    assert svc.invocation_id == "2026-12-24T04:00:00.123456789Z"
    assert svc.enabled is True
    assert svc.stop_timeout_sec == 30.0
    assert stats_calls == 1

    # Second refresh within TTL reuses cached stats
    await ctrl.list_services(include_all=False)
    assert stats_calls == 1

    # Stats failure degrades gracefully without failing list_services
    stats_should_fail = True
    ctrl._stats_cache_ts = 0.0
    degraded_call = await ctrl.list_services(include_all=False)
    assert len(degraded_call) == 1
    assert degraded_call[0].ref.name == "api-web"


async def test_podman_list_services_stopped_no_invocation_id(monkeypatch) -> None:
    cid = "aaaa1111bbbb2222"
    ps_array = json.dumps(
        [
            {
                "Id": cid,
                "Names": ["lunarium-postgres"],
                "Labels": {"io.podman.compose.project": "lunarium"},
            }
        ]
    )
    inspect_payload = json.dumps(
        [
            _sample_inspect(
                cid=cid,
                name="lunarium-postgres",
                status="exited",
                pid=0,
                exit_code=137,
                oom_killed=True,
                health=None,
                labels={"io.podman.compose.project": "lunarium"},
            )
        ]
    )

    async def fake_run(args: list[str], *, timeout_sec: float = 15.0):
        if args[1] == "ps":
            assert "--format" in args and args[args.index("--format") + 1] == "json"
            return 0, ps_array, "", 0.01
        if args[1] == "inspect":
            return 0, inspect_payload, "", 0.01
        return 0, "[]", "", 0.01

    ctrl = ContainerController(
        controller_id="podman",
        engine="podman",
        compose_project="lunarium",
        default_focus_only=False,
    )
    monkeypatch.setattr(ctrl, "_run_cmd", fake_run)

    items = await ctrl.list_services(include_all=True)
    assert len(items) == 1
    pg = items[0]
    assert pg.ref.name == "lunarium-postgres"
    assert pg.status is ServiceStatus.FAILED
    assert pg.raw_status == "exited (OOMKilled)"
    assert pg.pid is None
    assert pg.invocation_id is None


async def test_get_detail_and_sanitized_config_never_leak_secrets(monkeypatch) -> None:
    inspect_payload = json.dumps([_sample_inspect(cid="abcdef0123456789", name="lunarium-postgres")])
    ctrl = ContainerController(controller_id="podman", engine="podman")

    async def fake_run(args: list[str], *, timeout_sec: float = 15.0):
        return 0, inspect_payload, "", 0.01

    monkeypatch.setattr(ctrl, "_run_cmd", fake_run)

    detail = await ctrl.get_detail("lunarium-postgres")
    props = dict(detail.properties)
    assert props["Image"] == "postgres:17"
    assert props["Health"] == "healthy"
    assert props["RestartPolicy"] == "unless-stopped"
    assert props["ComposeProject"] == "lunarium"
    assert "127.0.0.1:5432->5432/tcp" in props["Ports"]

    doc = await ctrl.get_config("lunarium-postgres")
    assert doc is not None
    assert doc.syntax == "json"
    assert doc.editable is False
    parsed = json.loads(doc.content)
    assert parsed["EnvKeys"] == ["API_KEY", "PGDATA", "POSTGRES_PASSWORD"]
    assert "app.secret_token" not in parsed["Labels"]
    assert parsed["Labels"]["app.tier"] == "db"
    for forbidden in ("supersecret", "sk-123", "xyz"):
        assert forbidden not in doc.content


async def test_actions_pause_unpause_kill_and_readonly(monkeypatch) -> None:
    calls: list[list[str]] = []

    async def fake_run(args: list[str], *, timeout_sec: float = 15.0):
        calls.append(args)
        return 0, "ok\n", "", 0.05

    ctrl = ContainerController(controller_id="docker", engine="docker")
    monkeypatch.setattr(ctrl, "_run_cmd", fake_run)

    assert ctrl.get_actions(None) == []

    running_svc = ServiceSummary(
        ref=ServiceRef("docker", "api"),
        status=ServiceStatus.RUNNING,
        raw_status="running (healthy)",
    )
    run_actions = {a.id: a for a in ctrl.get_actions(running_svc)}
    assert "pause" in run_actions and "unpause" not in run_actions
    assert run_actions["kill"].danger is DangerLevel.STRICT

    paused_svc = ServiceSummary(
        ref=ServiceRef("docker", "api"),
        status=ServiceStatus.DEGRADED,
        raw_status="paused",
    )
    paused_actions = {a.id: a for a in ctrl.get_actions(paused_svc)}
    assert "unpause" in paused_actions and "pause" not in paused_actions

    res = await ctrl.execute_action("restart", "api")
    assert res.ok
    assert calls[-1] == ["docker", "restart", "api"]

    ro_ctrl = ContainerController(controller_id="docker-ro", engine="docker", read_only=True)
    ro_res = await ro_ctrl.execute_action("stop", "api")
    assert not ro_res.ok
    assert "只读" in ro_res.message


async def test_fetch_logs_interleaves_stdout_stderr_and_builds_args(monkeypatch) -> None:
    ctrl = ContainerController(controller_id="docker", engine="docker")

    args_cur = ctrl._build_logs_args(
        "api",
        LogQuery(lines=50, time_range=LogTimeRange.CURRENT_RUN, invocation_id="2026-12-24T04:00:00Z"),
        follow=True,
    )
    assert "--timestamps" in args_cur
    assert "--since" in args_cur and "2026-12-24T04:00:00Z" in args_cur
    assert "-f" in args_cur
    assert args_cur[-1] == "api"

    args_15m = ctrl._build_logs_args("api", LogQuery(lines=20, time_range=LogTimeRange.MIN_15), follow=False)
    assert "15m" in args_15m and "-f" not in args_15m

    args_all = ctrl._build_logs_args("api", LogQuery(lines=20, time_range=LogTimeRange.ALL), follow=False)
    assert "--since" not in args_all

    stdout_text = (
        "2026-12-24T05:00:01.000000000Z line 1\n"
        "2026-12-24T05:00:03.000000000Z line 3\n"
    )
    stderr_text = "2026-12-24T05:00:02.000000000Z boom 2\n"

    async def fake_run(args: list[str], *, timeout_sec: float = 15.0):
        return 0, stdout_text, stderr_text, 0.01

    monkeypatch.setattr(ctrl, "_run_cmd", fake_run)

    entries = await ctrl.fetch_logs("api", LogQuery(lines=10, time_range=LogTimeRange.ALL))
    assert [(e.message, e.source, e.level) for e in entries] == [
        ("line 1", "stdout", LogLevel.INFO),
        ("boom 2", "stderr", LogLevel.ERROR),
        ("line 3", "stdout", LogLevel.INFO),
    ]


async def test_stream_logs_dual_pipe_and_clean_termination(monkeypatch) -> None:
    ctrl = ContainerController(controller_id="docker", engine="docker", bin_path=sys.executable)
    script = (
        "import sys, time; "
        "print('2026-12-24T05:00:01Z from-out', flush=True); "
        "print('2026-12-24T05:00:02Z from-err', file=sys.stderr, flush=True); "
        "time.sleep(30)"
    )
    monkeypatch.setattr(
        ctrl,
        "_build_logs_args",
        lambda service_name, query, *, follow: [sys.executable, "-u", "-c", script],
    )

    stream = ctrl.stream_logs("api", LogQuery(lines=10, time_range=LogTimeRange.ALL))
    got = [
        await asyncio.wait_for(anext(stream), timeout=2.0),
        await asyncio.wait_for(anext(stream), timeout=2.0),
    ]
    await stream.aclose()

    assert {(e.message, e.source, e.level) for e in got} == {
        ("from-out", "stdout", LogLevel.INFO),
        ("from-err", "stderr", LogLevel.ERROR),
    }
    assert not ctrl._active_procs


async def test_probe_registry_protocol_and_restarting_crash_loop(monkeypatch) -> None:
    # Docker without Server dict is reported unavailable
    docker = ContainerController(controller_id="docker", engine="docker", bin_path=sys.executable)

    async def fake_docker_no_server(args: list[str], *, timeout_sec: float = 15.0):
        return 0, json.dumps({"Client": {"Version": "27.4.0"}}), "", 0.01

    monkeypatch.setattr(docker, "_run_cmd", fake_docker_no_server)
    d_probe = await docker.probe()
    assert not d_probe.available

    # Rootless Podman with Client only is reported available
    podman = ContainerController(controller_id="podman", engine="podman", bin_path=sys.executable)

    async def fake_podman_client_only(args: list[str], *, timeout_sec: float = 15.0):
        return 0, json.dumps({"Client": {"Version": "5.3.1"}}), "", 0.01

    monkeypatch.setattr(podman, "_run_cmd", fake_podman_client_only)
    p_probe = await podman.probe()
    assert p_probe.available
    assert "5.3.1" in p_probe.version

    # Registry registrations
    reg = ControllerRegistry(load_entry_points=False)
    for t in ("docker", "podman", "container"):
        assert t in reg.types
    created = reg.create(ControllerConfig(id="c1", type="podman", options={"include_stats": False}))
    assert isinstance(created, ServiceController)
    assert isinstance(created, ContainerController)
    assert created.engine == "podman"
    assert ControllerCapability.CURRENT_RUN_LOGS in created.capabilities
    assert ControllerCapability.METRICS_CPU in created.capabilities

    detector = CrashLoopDetector()
    info = detector.observe(
        ServiceSummary(
            ref=ServiceRef("docker", "flapping"),
            status=ServiceStatus.DEGRADED,
            raw_status="restarting",
            restarts=4,
        )
    )
    assert info.is_crash_loop is True
