"""Unit tests for SystemdController parsing and command construction without a live D-Bus."""

from __future__ import annotations

import json

from servo.controllers.systemd import (
    SystemdController,
    map_systemd_status,
    parse_exec_start,
    parse_journal_json_line,
    parse_systemctl_show_blocks,
    parse_systemd_duration,
    parse_systemd_timestamp,
    parse_unit_names_from_json,
)
from servo.models import LogLevel, LogQuery, LogTimeRange, ServiceStatus


def test_parse_systemd_duration() -> None:
    assert parse_systemd_duration("2min 30s") == 150.0
    assert parse_systemd_duration("90s") == 90.0
    assert parse_systemd_duration("1h 2min 500ms") == 3720.5
    assert parse_systemd_duration("infinity") is None
    assert parse_systemd_duration("") is None


def test_parse_systemd_timestamp() -> None:
    dt = parse_systemd_timestamp("@1766045554")
    assert dt is not None
    assert int(dt.timestamp()) == 1766045554
    assert parse_systemd_timestamp("@0") is None
    assert parse_systemd_timestamp("n/a") is None


def test_parse_exec_start() -> None:
    raw = "{ path=/home/cyanflower/services/Bot ; argv[]=/home/cyanflower/services/Bot --prod ; ignore_errors=no }"
    assert parse_exec_start(raw) == "/home/cyanflower/services/Bot --prod"


def test_parse_systemctl_show_blocks_and_summary() -> None:
    sample = (
        "Id=lunariumbot-archive.service\n"
        "LoadState=loaded\n"
        "ActiveState=active\n"
        "SubState=running\n"
        "UnitFileState=enabled\n"
        "MainPID=18421\n"
        "NRestarts=2\n"
        "ActiveEnterTimestamp=@1766045554\n"
        "MemoryCurrent=104857600\n"
        "Description=Lunarium Archive Bot\n"
        "InvocationID=abcdef0123456789\n"
        "TimeoutStopUSec=2min 30s\n\n"
        "Id=broken.service\n"
        "ActiveState=activating\n"
        "SubState=auto-restart\n"
        "MemoryCurrent=18446744073709551615\n"
        "MainPID=0\n"
    )
    blocks = parse_systemctl_show_blocks(sample)
    assert len(blocks) == 2

    ctrl = SystemdController(controller_id="user-systemd", scope="user")
    s1 = ctrl._block_to_summary(blocks[0])
    assert s1.status is ServiceStatus.RUNNING
    assert s1.pid == 18421
    assert s1.restarts == 2
    assert s1.memory_bytes == 104857600
    assert s1.enabled is True
    assert s1.stop_timeout_sec == 150.0
    assert s1.invocation_id == "abcdef0123456789"

    s2 = ctrl._block_to_summary(blocks[1])
    assert s2.status is ServiceStatus.DEGRADED
    assert s2.memory_bytes is None  # UINT64_MAX treated as unset
    assert s2.pid is None


def test_parse_unit_names_from_json() -> None:
    payload = json.dumps(
        [
            {"unit_file": "lunariumbot-archive.service", "state": "enabled"},
            {"unit_file": "lunariumbot-ticket.service", "state": "enabled"},
        ]
    )
    assert parse_unit_names_from_json(payload, "unit_file") == [
        "lunariumbot-archive.service",
        "lunariumbot-ticket.service",
    ]


def test_parse_journal_json_line_including_byte_array_message() -> None:
    normal_line = json.dumps(
        {
            "__REALTIME_TIMESTAMP": "1766045554123456",
            "PRIORITY": "3",
            "MESSAGE": "Connection refused",
            "_PID": "999",
            "_SYSTEMD_INVOCATION_ID": "inv123",
            "_TRANSPORT": "stdout",
        }
    )
    entry = parse_journal_json_line(normal_line)
    assert entry is not None
    assert entry.level is LogLevel.ERROR
    assert entry.message == "Connection refused"
    assert entry.pid == 999
    assert entry.invocation_id == "inv123"
    assert entry.timestamp is not None

    binary_msg_line = json.dumps(
        {
            "__REALTIME_TIMESTAMP": "1766045555000000",
            "PRIORITY": "6",
            "MESSAGE": [72, 101, 108, 108, 111, 255],
        }
    )
    b_entry = parse_journal_json_line(binary_msg_line)
    assert b_entry is not None
    assert b_entry.message.startswith("Hello")


def test_journal_query_args_invocation_and_since() -> None:
    ctrl = SystemdController(controller_id="u", scope="user")
    q_cur = LogQuery(
        lines=200,
        time_range=LogTimeRange.CURRENT_RUN,
        invocation_id="abc123",
    )
    args = ctrl._build_journal_args("lunariumbot-archive.service", q_cur, follow=True)
    assert "--user" in args
    assert "_SYSTEMD_INVOCATION_ID=abc123" in args
    assert "-f" in args

    q_1h = LogQuery(lines=100, time_range=LogTimeRange.HOUR_1)
    args_1h = ctrl._build_journal_args("lunariumbot-archive.service", q_1h, follow=False)
    assert "--since" in args_1h
    assert "-1h" in args_1h
    assert "-f" not in args_1h


def test_map_systemd_status_variants() -> None:
    assert map_systemd_status("failed", "failed")[0] is ServiceStatus.FAILED
    assert map_systemd_status("inactive", "dead")[0] is ServiceStatus.STOPPED
    assert map_systemd_status("deactivating", "stop-sigterm")[0] is ServiceStatus.STOPPING


async def test_list_services_deduplicates_resolved_alias_ids(monkeypatch) -> None:
    ctrl = SystemdController(controller_id="user-systemd", scope="user")

    async def fake_discover(*, include_all: bool = False) -> list[str]:
        return ["dbus.service", "dbus-broker.service"]

    async def fake_show(unit_names: list[str]) -> list[dict[str, str]]:
        return [
            {
                "Id": "dbus-broker.service",
                "LoadState": "loaded",
                "ActiveState": "active",
                "SubState": "running",
                "MainPID": "123",
            },
            {
                "Id": "dbus-broker.service",
                "LoadState": "loaded",
                "ActiveState": "active",
                "SubState": "running",
                "MainPID": "123",
            },
        ]

    monkeypatch.setattr(ctrl, "_discover_unit_names", fake_discover)
    monkeypatch.setattr(ctrl, "_show_units", fake_show)

    services = await ctrl.list_services(include_all=True)

    assert [s.ref.name for s in services] == ["dbus-broker.service"]
    assert services[0].status is ServiceStatus.RUNNING
