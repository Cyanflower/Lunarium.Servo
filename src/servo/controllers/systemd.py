"""Systemd service controller supporting both --user and --system scopes."""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import json
import os
import re
import shutil
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime

from servo.core.config import ConfigError, ControllerConfig
from servo.interfaces import ProbeResult
from servo.models import (
    ActionDef,
    ActionResult,
    ActionScope,
    ConfigDocument,
    ControllerCapability,
    DangerLevel,
    LogEntry,
    LogLevel,
    LogQuery,
    LogTimeRange,
    ServiceDetail,
    ServiceRef,
    ServiceStatus,
    ServiceSummary,
)

_SHOW_PROPERTIES = (
    "Id",
    "LoadState",
    "ActiveState",
    "SubState",
    "UnitFileState",
    "MainPID",
    "NRestarts",
    "ActiveEnterTimestamp",
    "MemoryCurrent",
    "Description",
    "InvocationID",
    "ExecStart",
    "FragmentPath",
    "TimeoutStopUSec",
    "Restart",
    "WorkingDirectory",
    "User",
    "Group",
    "Result",
)

_DURATION_PART_RE = re.compile(
    r"(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>month|usec|min|ms|us|y|w|d|h|m|s)\b",
    re.IGNORECASE,
)

_DURATION_FACTORS: dict[str, float] = {
    "y": 31_557_600.0,
    "month": 2_629_800.0,
    "w": 604_800.0,
    "d": 86_400.0,
    "h": 3600.0,
    "min": 60.0,
    "m": 60.0,
    "s": 1.0,
    "ms": 1e-3,
    "us": 1e-6,
    "usec": 1e-6,
}

_EXEC_ARGV_RE = re.compile(r"argv\[\]=([^;]+)")
_EXEC_PATH_RE = re.compile(r"path=([^;]+)")

_UINT64_UNSET_THRESHOLD = 1 << 63

_JOURNAL_PRIORITY_MAP: dict[int, LogLevel] = {
    0: LogLevel.FATAL,
    1: LogLevel.FATAL,
    2: LogLevel.FATAL,
    3: LogLevel.ERROR,
    4: LogLevel.WARN,
    5: LogLevel.INFO,
    6: LogLevel.INFO,
    7: LogLevel.DEBUG,
}


def parse_systemd_duration(raw: str | None) -> float | None:
    """Parse systemd duration strings like '2min 30s', '90s', '500ms' into seconds."""
    if not raw:
        return None
    text = raw.strip().lower()
    if text in {"infinity", "n/a", "[not set]", ""}:
        return None
    total = 0.0
    matched = False
    for match in _DURATION_PART_RE.finditer(text):
        matched = True
        value = float(match.group("val"))
        unit = match.group("unit").lower()
        total += value * _DURATION_FACTORS[unit]
    return total if matched else None


def parse_systemd_timestamp(raw: str | None) -> datetime | None:
    """Parse systemctl --timestamp=unix ('@1766045554') or standard UTC/ISO timestamps."""
    if not raw:
        return None
    text = raw.strip()
    if text in {"", "n/a", "0", "@0"}:
        return None
    if text.startswith("@"):
        try:
            return datetime.fromtimestamp(float(text[1:]), tz=UTC)
        except ValueError:
            return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    except ValueError:
        pass
    for fmt in ("%a %Y-%m-%d %H:%M:%S %Z", "%Y-%m-%d %H:%M:%S %Z"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def parse_exec_start(raw: str | None) -> str:
    """Extract clean command string from systemd's structured ExecStart representation."""
    if not raw:
        return ""
    argv_match = _EXEC_ARGV_RE.search(raw)
    if argv_match:
        return argv_match.group(1).strip()
    path_match = _EXEC_PATH_RE.search(raw)
    if path_match:
        return path_match.group(1).strip()
    return raw.strip()


def map_systemd_status(active_state: str, sub_state: str) -> tuple[ServiceStatus, str]:
    """Map systemd ActiveState + SubState to normalized ServiceStatus and raw label."""
    active = active_state.strip().lower()
    sub = sub_state.strip().lower()
    raw = f"{active} ({sub})" if sub else (active or "unknown")

    if active == "active":
        return ServiceStatus.RUNNING, raw
    if active == "activating":
        if "auto-restart" in sub or "start-limit" in sub:
            return ServiceStatus.DEGRADED, raw
        return ServiceStatus.STARTING, raw
    if active == "deactivating":
        return ServiceStatus.STOPPING, raw
    if active == "reloading":
        return ServiceStatus.RELOADING, raw
    if active == "failed":
        return ServiceStatus.FAILED, raw
    if active == "inactive":
        return ServiceStatus.STOPPED, raw
    return ServiceStatus.UNKNOWN, raw


def parse_systemctl_show_blocks(output: str) -> list[dict[str, str]]:
    """Parse multi-unit output from `systemctl show` into property dicts."""
    blocks: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in output.splitlines():
        if not line.strip():
            if current:
                blocks.append(current)
                current = {}
            continue
        key, sep, value = line.partition("=")
        if sep:
            current[key.strip()] = value
    if current:
        blocks.append(current)
    return blocks


def parse_unit_names_from_json(output: str, field_name: str) -> list[str]:
    """Parse unit names from `systemctl list-units|list-unit-files --output=json`."""
    try:
        items = json.loads(output)
    except json.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []
    names: list[str] = []
    for item in items:
        if isinstance(item, dict):
            name = item.get(field_name)
            if isinstance(name, str) and name:
                names.append(name)
    return names


def parse_journal_json_line(line: str) -> LogEntry | None:
    """Parse a single `journalctl -o json` NDJSON line into a normalized LogEntry."""
    text = line.strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        return LogEntry(timestamp=None, level=LogLevel.UNKNOWN, message=text, raw=text)

    if not isinstance(obj, dict):
        return None

    ts: datetime | None = None
    raw_ts = obj.get("__REALTIME_TIMESTAMP")
    if isinstance(raw_ts, str) and raw_ts.isdigit():
        ts = datetime.fromtimestamp(int(raw_ts) / 1_000_000.0, tz=UTC)
    elif isinstance(raw_ts, int):
        ts = datetime.fromtimestamp(raw_ts / 1_000_000.0, tz=UTC)

    raw_msg = obj.get("MESSAGE", "")
    if isinstance(raw_msg, list):
        # Non-UTF-8 byte array emitted by journald
        message = bytes(b & 0xFF for b in raw_msg if isinstance(b, int)).decode(
            "utf-8", errors="replace"
        )
    elif raw_msg is None:
        message = ""
    else:
        message = str(raw_msg)

    level = LogLevel.UNKNOWN
    raw_prio = obj.get("PRIORITY")
    if raw_prio is not None:
        try:
            level = _JOURNAL_PRIORITY_MAP.get(int(raw_prio), LogLevel.UNKNOWN)
        except (TypeError, ValueError):
            level = LogLevel.UNKNOWN

    pid: int | None = None
    raw_pid = obj.get("_PID")
    if raw_pid is not None:
        try:
            pid = int(raw_pid)
        except (TypeError, ValueError):
            pid = None

    inv = obj.get("_SYSTEMD_INVOCATION_ID")
    transport = obj.get("_TRANSPORT")
    cursor = obj.get("__CURSOR")

    return LogEntry(
        timestamp=ts,
        level=level,
        message=message,
        raw=text,
        source=str(transport) if transport else "journal",
        pid=pid,
        invocation_id=str(inv) if inv else None,
        cursor=str(cursor) if cursor else None,
    )


def _matches_any_pattern(unit_name: str, patterns: list[str]) -> bool:
    short = unit_name.removesuffix(".service")
    for pattern in patterns:
        if fnmatch.fnmatchcase(unit_name, pattern) or fnmatch.fnmatchcase(short, pattern):
            return True
    return False


class SystemdController:
    """ServiceController implementation backed by systemctl and journalctl."""

    type_name = "systemd"

    def __init__(
        self,
        *,
        controller_id: str,
        scope: str = "user",
        display_name: str | None = None,
        read_only: bool | None = None,
        focus_patterns: list[str] | None = None,
        default_focus_only: bool = True,
        systemctl_bin: str = "systemctl",
        journalctl_bin: str = "journalctl",
    ) -> None:
        if scope not in {"user", "system"}:
            raise ConfigError(f"systemd 控制器 scope 无效: {scope!r} (可选 'user' 或 'system')")

        self.id = controller_id
        self.scope = scope
        self.display_name = display_name or (
            "systemd --user" if scope == "user" else "systemd (system)"
        )
        # Never block waiting for sudo/polkit on system scope as non-root user
        if read_only is None:
            self.read_only = scope == "system" and os.geteuid() != 0
        else:
            self.read_only = read_only

        self.focus_patterns = list(focus_patterns or [])
        self.default_focus_only = default_focus_only
        self._systemctl_bin = systemctl_bin
        self._journalctl_bin = journalctl_bin
        self._active_procs: set[asyncio.subprocess.Process] = set()

        caps = (
            ControllerCapability.FOLLOW_LOGS
            | ControllerCapability.LEVEL_FILTER
            | ControllerCapability.SINCE_FILTER
            | ControllerCapability.CURRENT_RUN_LOGS
            | ControllerCapability.VIEW_CONFIG
            | ControllerCapability.METRICS_MEMORY
            | ControllerCapability.RESTART_COUNT
        )
        if not self.read_only:
            caps |= (
                ControllerCapability.START
                | ControllerCapability.STOP
                | ControllerCapability.RESTART
                | ControllerCapability.RELOAD
                | ControllerCapability.EDIT_CONFIG
                | ControllerCapability.ENABLE_DISABLE
                | ControllerCapability.DAEMON_RELOAD
                | ControllerCapability.RESET_FAILED
            )
        self.capabilities = caps

    def _scope_flags(self) -> list[str]:
        return ["--user"] if self.scope == "user" else []

    def _systemctl_base(self) -> list[str]:
        return [self._systemctl_bin, *self._scope_flags(), "--no-pager", "--no-ask-password"]

    async def _run_cmd(
        self,
        args: list[str],
        *,
        timeout_sec: float = 15.0,
    ) -> tuple[int, str, str, float]:
        t0 = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        except TimeoutError:
            await self._terminate_proc(proc)
            return (
                124,
                "",
                f"命令执行超时（>{timeout_sec:.0f}s）: {' '.join(args[:4])}",
                time.monotonic() - t0,
            )
        except asyncio.CancelledError:
            await self._terminate_proc(proc)
            raise

        return (
            proc.returncode if proc.returncode is not None else -1,
            stdout_b.decode("utf-8", errors="replace"),
            stderr_b.decode("utf-8", errors="replace"),
            time.monotonic() - t0,
        )

    @staticmethod
    async def _terminate_proc(proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=1.5)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()

    async def probe(self) -> ProbeResult:
        if shutil.which(self._systemctl_bin) is None:
            return ProbeResult(available=False, detail=f"未找到 {self._systemctl_bin}")

        ver_rc, ver_out, _, _ = await self._run_cmd([self._systemctl_bin, "--version"], timeout_sec=5.0)
        version = ver_out.splitlines()[0].strip() if ver_rc == 0 and ver_out.strip() else ""

        rc, out, err, _ = await self._run_cmd(
            [*self._systemctl_base(), "is-system-running"],
            timeout_sec=5.0,
        )
        state_text = out.strip() or err.strip()
        # `is-system-running` returns non-zero for `degraded` or `starting`, both mean bus is reachable!
        reachable_states = {"running", "degraded", "starting", "maintenance", "initializing"}
        if rc == 0 or state_text.lower() in reachable_states:
            return ProbeResult(available=True, detail=state_text or "ok", version=version)

        return ProbeResult(
            available=False,
            detail=err.strip() or out.strip() or f"systemctl 不可用 (rc={rc})",
            version=version,
        )

    async def _discover_unit_names(self, *, include_all: bool) -> list[str]:
        unit_files_task = self._run_cmd(
            [
                *self._systemctl_base(),
                "list-unit-files",
                "--type=service",
                "--no-legend",
                "--output=json",
            ],
            timeout_sec=10.0,
        )
        units_task = self._run_cmd(
            [
                *self._systemctl_base(),
                "list-units",
                "--type=service",
                "--all",
                "--no-legend",
                "--output=json",
            ],
            timeout_sec=10.0,
        )
        (rc_files, out_files, _, _), (rc_units, out_units, _, _) = await asyncio.gather(
            unit_files_task, units_task
        )

        names: set[str] = set()
        if rc_files == 0:
            parsed = parse_unit_names_from_json(out_files, "unit_file")
            if parsed:
                names.update(parsed)
            else:
                names.update(self._parse_plain_unit_column(out_files))

        if rc_units == 0:
            parsed = parse_unit_names_from_json(out_units, "unit")
            if parsed:
                names.update(parsed)
            else:
                names.update(self._parse_plain_unit_column(out_units))

        # Exclude uninstantiated templates (foo@.service)
        concrete = sorted(n for n in names if n.endswith(".service") and not n.endswith("@.service"))

        if not include_all and self.default_focus_only and self.focus_patterns:
            concrete = [n for n in concrete if _matches_any_pattern(n, self.focus_patterns)]

        return concrete

    @staticmethod
    def _parse_plain_unit_column(output: str) -> list[str]:
        units: list[str] = []
        for line in output.splitlines():
            parts = line.split()
            if not parts:
                continue
            token = parts[0].lstrip("●* ")
            if token.endswith(".service"):
                units.append(token)
        return units

    async def _show_units(self, unit_names: list[str]) -> list[dict[str, str]]:
        if not unit_names:
            return []

        chunk_size = 60
        chunks = [unit_names[i : i + chunk_size] for i in range(0, len(unit_names), chunk_size)]
        prop_arg = ",".join(_SHOW_PROPERTIES)

        async def _run_chunk(chunk: list[str]) -> list[dict[str, str]]:
            args = [
                *self._systemctl_base(),
                "show",
                "--timestamp=unix",
                f"--property={prop_arg}",
                *chunk,
            ]
            rc, out, err, _ = await self._run_cmd(args, timeout_sec=15.0)
            if rc != 0:
                raise RuntimeError(err.strip() or f"systemctl show failed (rc={rc})")
            return parse_systemctl_show_blocks(out)

        results = await asyncio.gather(*(_run_chunk(c) for c in chunks))
        return [block for group in results for block in group]

    def _block_to_summary(self, props: dict[str, str]) -> ServiceSummary:
        name = props.get("Id", "unknown.service")
        status, raw_status = map_systemd_status(
            props.get("ActiveState", ""),
            props.get("SubState", ""),
        )

        pid_raw = props.get("MainPID", "")
        pid = int(pid_raw) if pid_raw.isdigit() and int(pid_raw) > 0 else None

        restarts_raw = props.get("NRestarts", "")
        restarts = int(restarts_raw) if restarts_raw.isdigit() else None

        mem_raw = props.get("MemoryCurrent", "")
        memory_bytes: int | None = None
        if mem_raw.isdigit():
            val = int(mem_raw)
            if 0 < val < _UINT64_UNSET_THRESHOLD:
                memory_bytes = val

        uf_state = props.get("UnitFileState", "").strip().lower()
        enabled: bool | None
        if uf_state in {"enabled", "enabled-runtime"}:
            enabled = True
        elif uf_state in {"disabled", "masked", "masked-runtime"}:
            enabled = False
        else:
            enabled = None

        inv_raw = props.get("InvocationID", "").strip()
        invocation_id = inv_raw or None

        started_at = parse_systemd_timestamp(props.get("ActiveEnterTimestamp"))
        stop_timeout_sec = parse_systemd_duration(props.get("TimeoutStopUSec"))

        return ServiceSummary(
            ref=ServiceRef(controller_id=self.id, name=name),
            status=status,
            raw_status=raw_status,
            description=props.get("Description", ""),
            pid=pid,
            started_at=started_at,
            restarts=restarts,
            memory_bytes=memory_bytes,
            enabled=enabled,
            invocation_id=invocation_id,
            stop_timeout_sec=stop_timeout_sec,
            load_state=props.get("LoadState", ""),
        )

    async def list_services(self, *, include_all: bool = False) -> list[ServiceSummary]:
        unit_names = await self._discover_unit_names(include_all=include_all)
        if not unit_names:
            return []
        blocks = await self._show_units(unit_names)

        # `systemctl show` resolves unit aliases to their canonical Id. Since both
        # alias and canonical names can come from list-unit-files/list-units, dedupe
        # by the resolved Id rather than the input unit name.
        summaries: list[ServiceSummary] = []
        seen: set[str] = set()
        for block in blocks:
            name = block.get("Id")
            if not name or name in seen:
                continue
            seen.add(name)
            summaries.append(self._block_to_summary(block))
        return summaries

    async def get_detail(self, service_name: str) -> ServiceDetail:
        blocks = await self._show_units([service_name])
        if not blocks:
            raise RuntimeError(f"未找到服务单元: {service_name}")
        props = blocks[0]
        summary = self._block_to_summary(props)

        kv: list[tuple[str, str]] = [
            ("Unit", summary.ref.name),
            ("Scope", self.scope),
            ("LoadState", props.get("LoadState", "")),
            ("State", summary.raw_status),
            ("UnitFileState", props.get("UnitFileState", "") or "-"),
            ("Result", props.get("Result", "") or "-"),
            ("ExecStart", parse_exec_start(props.get("ExecStart")) or "-"),
            ("WorkingDirectory", props.get("WorkingDirectory", "") or "-"),
            ("FragmentPath", props.get("FragmentPath", "") or "-"),
            ("RestartPolicy", props.get("Restart", "") or "-"),
            ("TimeoutStop", props.get("TimeoutStopUSec", "") or "-"),
            ("InvocationID", summary.invocation_id or "-"),
        ]
        if props.get("User"):
            kv.append(("User", props["User"]))
        if props.get("Group"):
            kv.append(("Group", props["Group"]))

        return ServiceDetail(
            summary=summary,
            properties=kv,
            config_path=props.get("FragmentPath") or None,
        )

    async def get_config(self, service_name: str) -> ConfigDocument | None:
        rc, out, err, _ = await self._run_cmd(
            [*self._systemctl_base(), "cat", service_name],
            timeout_sec=10.0,
        )
        if rc != 0:
            return ConfigDocument(
                path=service_name,
                content=f"# 无法读取 Unit 文件 ({service_name}):\n# {err.strip()}",
                syntax="ini",
                editable=False,
            )

        path = service_name
        for line in out.splitlines():
            if line.startswith("# "):
                candidate = line[2:].strip()
                if candidate.startswith("/"):
                    path = candidate
                    break

        return ConfigDocument(
            path=path,
            content=out,
            syntax="ini",
            editable=not self.read_only and path.startswith("/"),
        )

    def get_actions(self, service: ServiceSummary | None = None) -> list[ActionDef]:
        actions: list[ActionDef] = [
            ActionDef(
                id="daemon-reload",
                label="Daemon Reload",
                scope=ActionScope.CONTROLLER,
                danger=DangerLevel.SAFE,
                description=f"重载 {self.display_name} 单元配置",
                mutating=True,
            )
        ]

        if service is None:
            return actions

        actions.extend(
            [
                ActionDef(
                    id="restart",
                    label="Restart",
                    scope=ActionScope.SERVICE,
                    danger=DangerLevel.CONFIRM,
                    shortcut="r",
                    description="平滑重启服务",
                ),
                ActionDef(
                    id="start",
                    label="Start",
                    scope=ActionScope.SERVICE,
                    danger=DangerLevel.SAFE,
                    shortcut="s",
                    description="启动服务",
                ),
                ActionDef(
                    id="stop",
                    label="Stop",
                    scope=ActionScope.SERVICE,
                    danger=DangerLevel.CONFIRM,
                    shortcut="x",
                    description="停止服务",
                ),
                ActionDef(
                    id="reload",
                    label="Reload",
                    scope=ActionScope.SERVICE,
                    danger=DangerLevel.CONFIRM,
                    shortcut="R",
                    description="向服务发送重载配置信号",
                ),
                ActionDef(
                    id="reset-failed",
                    label="Reset Failed",
                    scope=ActionScope.SERVICE,
                    danger=DangerLevel.SAFE,
                    description="清除服务的 failed 状态与启动频率限制",
                ),
            ]
        )

        if service.enabled is not True:
            actions.append(
                ActionDef(
                    id="enable",
                    label="Enable",
                    scope=ActionScope.SERVICE,
                    danger=DangerLevel.CONFIRM,
                    description="开启自启 (systemctl enable)",
                )
            )
        if service.enabled is not False:
            actions.append(
                ActionDef(
                    id="disable",
                    label="Disable",
                    scope=ActionScope.SERVICE,
                    danger=DangerLevel.CONFIRM,
                    description="取消自启 (systemctl disable)",
                )
            )
        return actions

    async def execute_action(
        self,
        action_id: str,
        service_name: str | None = None,
        *,
        timeout_sec: float | None = None,
    ) -> ActionResult:
        if self.read_only:
            return ActionResult(ok=False, message="控制器处于只读模式", exit_code=1)

        effective_timeout = timeout_sec if timeout_sec is not None else 120.0

        if action_id == "daemon-reload":
            args = [*self._systemctl_base(), "daemon-reload"]
        elif action_id in {"start", "stop", "restart", "reload", "enable", "disable", "reset-failed"}:
            if not service_name:
                return ActionResult(ok=False, message=f"{action_id} 缺少服务名称", exit_code=2)
            args = [*self._systemctl_base(), action_id, service_name]
        else:
            return ActionResult(ok=False, message=f"不支持的动作: {action_id}", exit_code=2)

        rc, out, err, elapsed = await self._run_cmd(args, timeout_sec=effective_timeout)
        ok = rc == 0
        detail = (err.strip() or out.strip())
        if ok:
            msg = f"{action_id} 完成 ({elapsed:.1f}s)" + (f": {detail}" if detail else "")
        else:
            msg = detail or f"{action_id} 失败 (rc={rc})"

        return ActionResult(
            ok=ok,
            message=msg,
            exit_code=rc,
            duration_sec=elapsed,
            stdout=out,
            stderr=err,
        )

    def _build_journal_args(
        self,
        service_name: str,
        query: LogQuery,
        *,
        follow: bool,
    ) -> list[str]:
        args = [self._journalctl_bin, *self._scope_flags(), "--no-pager", "-o", "json"]
        args.extend(["-u", service_name])

        if query.time_range is LogTimeRange.CURRENT_RUN and query.invocation_id:
            args.append(f"_SYSTEMD_INVOCATION_ID={query.invocation_id}")
        elif query.time_range is LogTimeRange.MIN_15:
            args.extend(["--since", "-15m"])
        elif query.time_range is LogTimeRange.HOUR_1:
            args.extend(["--since", "-1h"])
        elif query.time_range is LogTimeRange.HOUR_6:
            args.extend(["--since", "-6h"])
        elif query.time_range is LogTimeRange.TODAY:
            args.extend(["--since", "today"])

        if query.min_native_priority is not None:
            args.extend(["-p", str(query.min_native_priority)])

        args.extend(["-n", str(max(1, query.lines))])
        if follow:
            args.append("-f")
        return args

    async def fetch_logs(self, service_name: str, query: LogQuery) -> list[LogEntry]:
        args = self._build_journal_args(service_name, query, follow=False)
        rc, out, err, _ = await self._run_cmd(args, timeout_sec=15.0)
        if rc != 0 and not out.strip():
            raise RuntimeError(err.strip() or f"journalctl 返回失败 (rc={rc})")

        entries: list[LogEntry] = []
        for line in out.splitlines():
            parsed = parse_journal_json_line(line)
            if parsed is not None:
                entries.append(parsed)
        return entries

    async def stream_logs(self, service_name: str, query: LogQuery) -> AsyncIterator[LogEntry]:
        args = self._build_journal_args(service_name, query, follow=True)
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._active_procs.add(proc)
        try:
            assert proc.stdout is not None
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    break
                parsed = parse_journal_json_line(raw_line.decode("utf-8", errors="replace"))
                if parsed is not None:
                    yield parsed
        finally:
            self._active_procs.discard(proc)
            await self._terminate_proc(proc)

    async def close(self) -> None:
        procs = list(self._active_procs)
        self._active_procs.clear()
        if procs:
            await asyncio.gather(*(self._terminate_proc(p) for p in procs), return_exceptions=True)


def create_systemd_controller(cfg: ControllerConfig) -> SystemdController:
    """Factory entry point for instantiating SystemdController from ControllerConfig."""
    scope = str(cfg.options.get("scope", "user"))
    systemctl_bin = str(cfg.options.get("systemctl_bin", "systemctl"))
    journalctl_bin = str(cfg.options.get("journalctl_bin", "journalctl"))
    return SystemdController(
        controller_id=cfg.id,
        scope=scope,
        display_name=cfg.display_name,
        read_only=cfg.read_only,
        focus_patterns=cfg.focus_patterns,
        default_focus_only=cfg.default_focus_only,
        systemctl_bin=systemctl_bin,
        journalctl_bin=journalctl_bin,
    )
