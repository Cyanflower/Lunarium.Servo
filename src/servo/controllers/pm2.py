"""PM2 service controller supporting fork & cluster apps, safe config view, and file log tailing."""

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
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from servo.core.config import ControllerConfig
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
from servo.parsers import strip_ansi

_TAIL_MAX_BYTES = 512 * 1024
_STREAM_READ_CHUNK_BYTES = 256 * 1024

_CONFIG_ALLOWLIST_KEYS = (
    "name",
    "namespace",
    "exec_mode",
    "instances",
    "pm_exec_path",
    "pm_cwd",
    "exec_interpreter",
    "args",
    "node_args",
    "autorestart",
    "watch",
    "max_restarts",
    "min_uptime",
    "restart_delay",
    "kill_timeout",
    "listen_timeout",
    "max_memory_restart",
    "pm_out_log_path",
    "pm_err_log_path",
    "merge_logs",
    "log_date_format",
    "cron_restart",
    "node_version",
    "version",
)

_LOG_TS_RE = re.compile(
    r"^\s*(?P<ts>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)"
    r"(?P<sep>[:\s|]+)?(?P<rest>.*)$"
)


def extract_json_array(output: str) -> list[dict[str, Any]]:
    """Extract the JSON array payload from `pm2 jlist` stdout, tolerating banners and ANSI codes."""
    clean = strip_ansi(output).strip()
    if not clean:
        raise RuntimeError("pm2 jlist 返回为空")

    decoder = json.JSONDecoder()
    try:
        parsed = json.loads(clean)
        if isinstance(parsed, list):
            return [item for item in parsed if isinstance(item, dict)]
    except json.JSONDecodeError:
        pass

    pos = 0
    while True:
        idx = clean.find("[", pos)
        if idx == -1:
            break
        try:
            obj, _ = decoder.raw_decode(clean, idx)
        except json.JSONDecodeError:
            pos = idx + 1
            continue
        if isinstance(obj, list) and all(isinstance(item, dict) for item in obj):
            return obj
        pos = idx + 1

    raise RuntimeError("无法从 pm2 jlist 输出中解析 JSON 数组")


def map_pm2_status(raw: str | None) -> tuple[ServiceStatus, str]:
    """Map PM2 process status string to normalized ServiceStatus and raw label."""
    status_str = (raw or "").strip().lower()
    if not status_str:
        return ServiceStatus.UNKNOWN, "unknown"
    if status_str == "online":
        return ServiceStatus.RUNNING, "online"
    if status_str == "launching":
        return ServiceStatus.STARTING, "launching"
    if status_str == "stopping":
        return ServiceStatus.STOPPING, "stopping"
    if status_str == "stopped":
        return ServiceStatus.STOPPED, "stopped"
    if status_str == "one-launch-status":
        return ServiceStatus.STOPPED, "one-launch-status"
    if status_str == "errored":
        return ServiceStatus.FAILED, "errored"
    if status_str == "waiting restart":
        return ServiceStatus.DEGRADED, "waiting restart"
    return ServiceStatus.UNKNOWN, (raw or "unknown").strip()


def parse_pm2_uptime_ms(raw: Any) -> datetime | None:
    """Parse PM2 `pm_uptime` epoch milliseconds into a UTC-aware datetime."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        ms = float(raw)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000.0, tz=UTC)
    except (OSError, OverflowError, ValueError):
        return None


def parse_log_line_timestamp(line: str) -> tuple[datetime | None, str]:
    """Parse optional leading ISO-8601/PM2 date prefix from a log line.

    Returns (utc_datetime_or_none, message_without_duplicate_prefix).
    """
    clean = strip_ansi(line)
    match = _LOG_TS_RE.match(clean)
    if match is None:
        return None, line

    ts_raw = match.group("ts").replace(",", ".")
    if ts_raw.endswith("Z"):
        ts_raw = ts_raw[:-1] + "+00:00"
    elif re.search(r"[+-]\d{4}$", ts_raw):
        ts_raw = ts_raw[:-2] + ":" + ts_raw[-2:]

    try:
        dt = datetime.fromisoformat(ts_raw)
    except ValueError:
        return None, line

    if dt.tzinfo is None:
        local_tz = datetime.now().astimezone().tzinfo or UTC
        dt = dt.replace(tzinfo=local_tz)
    utc_dt = dt.astimezone(UTC)

    rest = match.group("rest")
    if rest:
        # Strip the leading timestamp prefix from the original line when possible to preserve ANSI colors
        stripped_prefix = re.sub(
            r"^\s*(?:\x1b\[[0-9;]*[A-Za-z])*"
            r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
            r"[:\s|]*",
            "",
            line,
            count=1,
        )
        return utc_dt, stripped_prefix if stripped_prefix else rest
    return utc_dt, line


def sanitize_pm2_config(procs: list[dict[str, Any]], service_name: str) -> ConfigDocument:
    """Build a sanitized JSON config snapshot from an explicit allowlist of non-secret fields."""
    first_env = procs[0].get("pm2_env") if procs else None
    pm2_env = first_env if isinstance(first_env, dict) else {}

    snapshot: dict[str, Any] = {}
    for key in _CONFIG_ALLOWLIST_KEYS:
        val = pm2_env.get(key)
        if val is None or val == "":
            continue
        snapshot[key] = val

    snapshot["pm_ids"] = [p.get("pm_id") for p in procs if p.get("pm_id") is not None]
    if "name" not in snapshot:
        snapshot["name"] = service_name

    return ConfigDocument(
        path=f"pm2://{service_name} (sanitized live config)",
        content=json.dumps(snapshot, indent=2, ensure_ascii=False),
        syntax="json",
        editable=False,
    )


def read_file_tail_lines(
    path: Path,
    max_lines: int,
    *,
    max_bytes: int = _TAIL_MAX_BYTES,
) -> list[str]:
    """Read up to `max_lines` trailing lines using a bounded seek from EOF."""
    if max_lines <= 0:
        return []
    try:
        size = path.stat().st_size
        if size <= 0:
            return []
        start = max(0, size - max_bytes)
        with path.open("rb") as fh:
            fh.seek(start)
            data = fh.read()
    except OSError:
        return []

    if start > 0:
        nl_idx = data.find(b"\n")
        data = data[nl_idx + 1 :] if nl_idx != -1 else b""

    if not data:
        return []

    lines = data.decode("utf-8", errors="replace").splitlines()
    return lines[-max_lines:]


def compute_since_cutoff(
    time_range: LogTimeRange,
    *,
    now: datetime | None = None,
) -> datetime | None:
    """Compute UTC lower bound for timestamped log lines given a LogTimeRange."""
    ref = now.astimezone(UTC) if now is not None else datetime.now(UTC)
    if time_range is LogTimeRange.MIN_15:
        return ref - timedelta(minutes=15)
    if time_range is LogTimeRange.HOUR_1:
        return ref - timedelta(hours=1)
    if time_range is LogTimeRange.HOUR_6:
        return ref - timedelta(hours=6)
    if time_range is LogTimeRange.TODAY:
        local_tz = datetime.now().astimezone().tzinfo or UTC
        local_now = ref.astimezone(local_tz)
        midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        return midnight.astimezone(UTC)
    return None


def _matches_any_pattern(name: str, patterns: list[str], *, group_clusters: bool) -> bool:
    base_name = name.rsplit("#", 1)[0] if not group_clusters and "#" in name else name
    for pattern in patterns:
        if fnmatch.fnmatchcase(name, pattern) or fnmatch.fnmatchcase(base_name, pattern):
            return True
    return False


def _pm2_env_of(proc: dict[str, Any]) -> dict[str, Any]:
    env = proc.get("pm2_env")
    return env if isinstance(env, dict) else {}


def _monit_of(proc: dict[str, Any]) -> dict[str, Any]:
    monit = proc.get("monit")
    return monit if isinstance(monit, dict) else {}


def _safe_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _proc_base_name(proc: dict[str, Any]) -> str:
    name = proc.get("name")
    if isinstance(name, str) and name:
        return name
    env_name = _pm2_env_of(proc).get("name")
    if isinstance(env_name, str) and env_name:
        return env_name
    return f"pm2-{proc.get('pm_id', 'unknown')}"


class PM2Controller:
    """ServiceController implementation backed by the PM2 CLI and its log files."""

    type_name = "pm2"

    def __init__(
        self,
        *,
        controller_id: str = "pm2",
        display_name: str | None = None,
        read_only: bool = False,
        focus_patterns: list[str] | None = None,
        default_focus_only: bool = True,
        pm2_bin: str = "pm2",
        pm2_home: str | None = None,
        namespace: str | None = None,
        group_clusters: bool = True,
        poll_interval_sec: float = 0.25,
    ) -> None:
        self.id = controller_id
        self.display_name = display_name or "pm2"
        self.read_only = read_only
        self.focus_patterns = list(focus_patterns or [])
        self.default_focus_only = default_focus_only
        self._pm2_bin = pm2_bin
        self._pm2_home = pm2_home
        self.namespace = namespace
        self.group_clusters = group_clusters
        self._poll_interval_sec = max(0.05, poll_interval_sec)
        self._active_procs: set[asyncio.subprocess.Process] = set()

        caps = (
            ControllerCapability.FOLLOW_LOGS
            | ControllerCapability.LEVEL_FILTER
            | ControllerCapability.SINCE_FILTER
            | ControllerCapability.VIEW_CONFIG
            | ControllerCapability.METRICS_MEMORY
            | ControllerCapability.METRICS_CPU
            | ControllerCapability.RESTART_COUNT
        )
        if not self.read_only:
            caps |= (
                ControllerCapability.START
                | ControllerCapability.STOP
                | ControllerCapability.RESTART
                | ControllerCapability.RELOAD
            )
        self.capabilities = caps

    def _build_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["NO_COLOR"] = "1"
        if self._pm2_home:
            env["PM2_HOME"] = self._pm2_home
        return env

    def _is_bin_available(self) -> bool:
        if shutil.which(self._pm2_bin) is not None:
            return True
        bin_path = Path(self._pm2_bin)
        return bin_path.is_file() and os.access(bin_path, os.X_OK)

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
            env=self._build_env(),
        )
        self._active_procs.add(proc)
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
        finally:
            self._active_procs.discard(proc)

        return (
            proc.returncode if proc.returncode is not None else -1,
            stdout_b.decode("utf-8", errors="replace"),
            stderr_b.decode("utf-8", errors="replace"),
            time.monotonic() - t0,
        )

    async def probe(self) -> ProbeResult:
        if not self._is_bin_available():
            return ProbeResult(available=False, detail=f"未找到 {self._pm2_bin}")

        rc, out, err, _ = await self._run_cmd([self._pm2_bin, "--version"], timeout_sec=5.0)
        if rc == 0:
            lines = [line.strip() for line in strip_ansi(out).splitlines() if line.strip()]
            ver = lines[-1] if lines else ""
            version = f"pm2 {ver}" if ver else "pm2"
            return ProbeResult(available=True, detail="ok", version=version)

        detail = strip_ansi(err or out).strip() or f"pm2 不可用 (rc={rc})"
        return ProbeResult(available=False, detail=detail)

    async def _fetch_jlist(self) -> list[dict[str, Any]]:
        # Never pass --silent to `pm2 jlist` because some PM2 versions suppress stdout.
        rc, out, err, _ = await self._run_cmd([self._pm2_bin, "jlist"], timeout_sec=10.0)
        if rc != 0:
            detail = strip_ansi(err or out).strip() or f"pm2 jlist failed (rc={rc})"
            raise RuntimeError(detail)

        procs = extract_json_array(out)
        if self.namespace is not None:
            procs = [
                p
                for p in procs
                if str(_pm2_env_of(p).get("namespace") or "default") == self.namespace
            ]
        return procs

    def _group_processes(self, procs: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for proc in procs:
            base = _proc_base_name(proc)
            if self.group_clusters:
                key = base
            else:
                pm_id = proc.get("pm_id", "unknown")
                key = f"{base}#{pm_id}"
            grouped.setdefault(key, []).append(proc)
        return grouped

    def _group_to_summary(self, service_name: str, procs: list[dict[str, Any]]) -> ServiceSummary:
        if len(procs) == 1:
            proc = procs[0]
            env = _pm2_env_of(proc)
            monit = _monit_of(proc)
            status, raw_status = map_pm2_status(env.get("status"))

            pid_raw = _safe_int(proc.get("pid"))
            pid = pid_raw if pid_raw and pid_raw > 0 else None

            started_at = (
                parse_pm2_uptime_ms(env.get("pm_uptime"))
                if status in {ServiceStatus.RUNNING, ServiceStatus.STARTING}
                else None
            )
            memory_bytes = _safe_int(monit.get("memory"))
            if memory_bytes is not None and memory_bytes < 0:
                memory_bytes = None
            cpu_percent = _safe_float(monit.get("cpu"))
            restarts = _safe_int(env.get("restart_time"))
            kill_timeout_ms = _safe_float(env.get("kill_timeout"))
            stop_timeout_sec = kill_timeout_ms / 1000.0 if kill_timeout_ms and kill_timeout_ms > 0 else None

            exec_path = str(env.get("pm_exec_path") or "")
            exec_mode = str(env.get("exec_mode") or "").replace("_mode", "")
            desc_parts = [p for p in (exec_mode, Path(exec_path).name if exec_path else "") if p]

            return ServiceSummary(
                ref=ServiceRef(controller_id=self.id, name=service_name),
                status=status,
                raw_status=raw_status,
                description=" · ".join(desc_parts),
                pid=pid,
                started_at=started_at,
                restarts=restarts,
                memory_bytes=memory_bytes,
                cpu_percent=cpu_percent,
                stop_timeout_sec=stop_timeout_sec,
                load_state=exec_mode or "pm2",
            )

        total = len(procs)
        online_count = 0
        waiting_count = 0
        launching_count = 0
        errored_count = 0
        total_mem = 0
        has_mem = False
        total_cpu = 0.0
        has_cpu = False
        total_restarts = 0
        has_restarts = False
        first_pid: int | None = None
        earliest_start: datetime | None = None
        max_stop_timeout: float | None = None
        exec_mode = ""

        for proc in procs:
            env = _pm2_env_of(proc)
            monit = _monit_of(proc)
            status, raw_status = map_pm2_status(env.get("status"))
            if not exec_mode:
                exec_mode = str(env.get("exec_mode") or "").replace("_mode", "")

            if status is ServiceStatus.RUNNING:
                online_count += 1
            elif raw_status == "waiting restart":
                waiting_count += 1
            elif status is ServiceStatus.STARTING:
                launching_count += 1
            elif status is ServiceStatus.FAILED:
                errored_count += 1

            pid_raw = _safe_int(proc.get("pid"))
            if first_pid is None and pid_raw and pid_raw > 0 and status in {
                ServiceStatus.RUNNING,
                ServiceStatus.STARTING,
            }:
                first_pid = pid_raw

            if status in {ServiceStatus.RUNNING, ServiceStatus.STARTING}:
                st = parse_pm2_uptime_ms(env.get("pm_uptime"))
                if st is not None and (earliest_start is None or st < earliest_start):
                    earliest_start = st

            mem = _safe_int(monit.get("memory"))
            if mem is not None and mem >= 0:
                total_mem += mem
                has_mem = True

            cpu = _safe_float(monit.get("cpu"))
            if cpu is not None:
                total_cpu += cpu
                has_cpu = True

            rst = _safe_int(env.get("restart_time"))
            if rst is not None:
                total_restarts += rst
                has_restarts = True

            kill_ms = _safe_float(env.get("kill_timeout"))
            if kill_ms and kill_ms > 0:
                sec = kill_ms / 1000.0
                if max_stop_timeout is None or sec > max_stop_timeout:
                    max_stop_timeout = sec

        if online_count == total:
            agg_status = ServiceStatus.RUNNING
            agg_raw = f"online ({online_count}/{total})"
        elif online_count > 0:
            agg_status = ServiceStatus.DEGRADED
            agg_raw = f"degraded ({online_count}/{total})"
        elif waiting_count > 0 or launching_count > 0:
            agg_status = ServiceStatus.DEGRADED if waiting_count > 0 else ServiceStatus.STARTING
            agg_raw = f"restarting ({online_count}/{total})"
        elif errored_count > 0:
            agg_status = ServiceStatus.FAILED
            agg_raw = f"errored (0/{total})"
        else:
            agg_status = ServiceStatus.STOPPED
            agg_raw = f"stopped (0/{total})"

        mode_label = exec_mode or "cluster"
        return ServiceSummary(
            ref=ServiceRef(controller_id=self.id, name=service_name),
            status=agg_status,
            raw_status=agg_raw,
            description=f"{mode_label} x{total}",
            pid=first_pid,
            started_at=earliest_start,
            restarts=total_restarts if has_restarts else None,
            memory_bytes=total_mem if has_mem else None,
            cpu_percent=total_cpu if has_cpu else None,
            stop_timeout_sec=max_stop_timeout,
            load_state=mode_label,
        )

    async def list_services(self, *, include_all: bool = False) -> list[ServiceSummary]:
        procs = await self._fetch_jlist()
        grouped = self._group_processes(procs)
        summaries: list[ServiceSummary] = []
        for service_name, group in grouped.items():
            if (
                not include_all
                and self.default_focus_only
                and self.focus_patterns
                and not _matches_any_pattern(
                    service_name,
                    self.focus_patterns,
                    group_clusters=self.group_clusters,
                )
            ):
                continue
            summaries.append(self._group_to_summary(service_name, group))
        return summaries

    async def get_detail(self, service_name: str) -> ServiceDetail:
        procs = await self._fetch_jlist()
        grouped = self._group_processes(procs)
        group = grouped.get(service_name)
        if not group:
            raise RuntimeError(f"未找到 PM2 进程: {service_name}")

        summary = self._group_to_summary(service_name, group)
        env = _pm2_env_of(group[0])
        online_count = sum(
            1 for p in group if map_pm2_status(_pm2_env_of(p).get("status"))[0] is ServiceStatus.RUNNING
        )
        instances_text = (
            f"{len(group)} ({online_count} online)" if len(group) > 1 else "1"
        )
        pm_ids = ", ".join(str(p.get("pm_id")) for p in group if p.get("pm_id") is not None) or "-"
        pids = (
            ", ".join(
                str(pid)
                for p in group
                if (pid := _safe_int(p.get("pid"))) is not None and pid > 0
            )
            or "-"
        )
        unstable_total = sum(_safe_int(_pm2_env_of(p).get("unstable_restarts")) or 0 for p in group)
        kill_ms = _safe_float(env.get("kill_timeout"))
        kill_text = f"{kill_ms / 1000.0:.1f}s" if kill_ms and kill_ms > 0 else "-"

        kv: list[tuple[str, str]] = [
            ("Name", service_name),
            ("Namespace", str(env.get("namespace") or "default")),
            ("State", summary.raw_status),
            ("ExecMode", str(env.get("exec_mode") or "-")),
            ("Instances", instances_text),
            ("PM2 IDs", pm_ids),
            ("PIDs", pids),
            ("Script", str(env.get("pm_exec_path") or "-")),
            ("WorkingDirectory", str(env.get("pm_cwd") or "-")),
            ("Interpreter", str(env.get("exec_interpreter") or "-")),
            ("NodeVersion", str(env.get("node_version") or "-")),
            (
                "Restarts",
                f"{summary.restarts if summary.restarts is not None else '-'}"
                + (f" (unstable: {unstable_total})" if unstable_total > 0 else ""),
            ),
            ("KillTimeout", kill_text),
            ("OutLog", str(env.get("pm_out_log_path") or "-")),
            ("ErrLog", str(env.get("pm_err_log_path") or "-")),
        ]
        return ServiceDetail(
            summary=summary,
            properties=kv,
            config_path=f"pm2://{service_name}",
        )

    async def get_config(self, service_name: str) -> ConfigDocument | None:
        procs = await self._fetch_jlist()
        grouped = self._group_processes(procs)
        group = grouped.get(service_name)
        if not group:
            return None
        return sanitize_pm2_config(group, service_name)

    def get_actions(self, service: ServiceSummary | None = None) -> list[ActionDef]:
        actions: list[ActionDef] = [
            ActionDef(
                id="save",
                label="PM2 Save",
                scope=ActionScope.CONTROLLER,
                danger=DangerLevel.SAFE,
                description="保存当前 PM2 进程列表 (pm2 save)",
                mutating=True,
            ),
            ActionDef(
                id="resurrect",
                label="PM2 Resurrect",
                scope=ActionScope.CONTROLLER,
                danger=DangerLevel.CONFIRM,
                description="从已保存快照恢复 PM2 进程列表 (pm2 resurrect)",
                mutating=True,
            ),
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
                    description="重启 PM2 进程",
                ),
                ActionDef(
                    id="start",
                    label="Start",
                    scope=ActionScope.SERVICE,
                    danger=DangerLevel.SAFE,
                    shortcut="s",
                    description="启动 PM2 进程",
                ),
                ActionDef(
                    id="stop",
                    label="Stop",
                    scope=ActionScope.SERVICE,
                    danger=DangerLevel.CONFIRM,
                    shortcut="x",
                    description="停止 PM2 进程",
                ),
                ActionDef(
                    id="reload",
                    label="Reload",
                    scope=ActionScope.SERVICE,
                    danger=DangerLevel.CONFIRM,
                    shortcut="R",
                    description="零停机重载 (pm2 reload)",
                ),
                ActionDef(
                    id="flush-logs",
                    label="Flush Logs",
                    scope=ActionScope.SERVICE,
                    danger=DangerLevel.CONFIRM,
                    description="清空该进程 PM2 日志文件 (pm2 flush)",
                ),
                ActionDef(
                    id="reset-restarts",
                    label="Reset Restarts",
                    scope=ActionScope.SERVICE,
                    danger=DangerLevel.SAFE,
                    description="重置重启计数器 (pm2 reset)",
                ),
            ]
        )
        return actions

    def _resolve_pm2_target(self, service_name: str) -> str:
        if not self.group_clusters and "#" in service_name:
            return service_name.rsplit("#", 1)[1]
        return service_name

    async def execute_action(
        self,
        action_id: str,
        service_name: str | None = None,
        *,
        timeout_sec: float | None = None,
    ) -> ActionResult:
        if self.read_only:
            return ActionResult(ok=False, message="控制器处于只读模式", exit_code=1)

        effective_timeout = timeout_sec if timeout_sec is not None else 60.0

        if action_id in {"save", "resurrect"}:
            args = [self._pm2_bin, action_id]
        elif action_id in {"start", "stop", "restart", "reload"}:
            if not service_name:
                return ActionResult(ok=False, message=f"{action_id} 缺少服务名称", exit_code=2)
            target = self._resolve_pm2_target(service_name)
            args = [self._pm2_bin, action_id, target]
        elif action_id == "flush-logs":
            if not service_name:
                return ActionResult(ok=False, message="flush-logs 缺少服务名称", exit_code=2)
            target = self._resolve_pm2_target(service_name)
            args = [self._pm2_bin, "flush", target]
        elif action_id == "reset-restarts":
            if not service_name:
                return ActionResult(ok=False, message="reset-restarts 缺少服务名称", exit_code=2)
            target = self._resolve_pm2_target(service_name)
            args = [self._pm2_bin, "reset", target]
        else:
            return ActionResult(ok=False, message=f"不支持的动作: {action_id}", exit_code=2)

        rc, out, err, elapsed = await self._run_cmd(args, timeout_sec=effective_timeout)
        ok = rc == 0
        if ok:
            # Avoid stuffing PM2's verbose ASCII status table into toast/audit messages.
            msg = f"{action_id} 完成 ({elapsed:.1f}s)"
        else:
            clean_err = strip_ansi(err).strip()
            if clean_err:
                msg = clean_err
            else:
                out_lines = [line.strip() for line in strip_ansi(out).splitlines() if line.strip()]
                msg = out_lines[-1] if out_lines else f"{action_id} 失败 (rc={rc})"

        return ActionResult(
            ok=ok,
            message=msg,
            exit_code=rc,
            duration_sec=elapsed,
            stdout=out,
            stderr=err,
        )

    async def _resolve_log_files(self, service_name: str) -> list[tuple[Path, str, LogLevel]]:
        procs = await self._fetch_jlist()
        grouped = self._group_processes(procs)
        group = grouped.get(service_name)
        if not group:
            return []
        return self._collect_log_files(group)

    @staticmethod
    def _collect_log_files(group: list[dict[str, Any]]) -> list[tuple[Path, str, LogLevel]]:
        files: list[tuple[Path, str, LogLevel]] = []
        seen: set[str] = set()
        # Collect stdout paths first so merged out==err logs keep source='stdout' / INFO level.
        for key, source, level in (
            ("pm_out_log_path", "stdout", LogLevel.INFO),
            ("pm_err_log_path", "stderr", LogLevel.ERROR),
        ):
            for proc in group:
                raw_path = _pm2_env_of(proc).get(key)
                if not isinstance(raw_path, str) or not raw_path.strip():
                    continue
                path_obj = Path(raw_path.strip())
                resolved_key = str(path_obj.resolve(strict=False))
                if resolved_key in seen:
                    continue
                seen.add(resolved_key)
                files.append((path_obj, source, level))
        return files

    def _lines_to_entries(
        self,
        files: list[tuple[Path, str, LogLevel]],
        query: LogQuery,
    ) -> list[LogEntry]:
        cutoff = compute_since_cutoff(query.time_range)
        entries: list[LogEntry] = []
        has_any_ts = False

        for path, source, default_level in files:
            for raw_line in read_file_tail_lines(path, query.lines):
                ts, message = parse_log_line_timestamp(raw_line)
                if ts is not None:
                    has_any_ts = True
                    if cutoff is not None and ts < cutoff:
                        continue
                entries.append(
                    LogEntry(
                        timestamp=ts,
                        level=default_level,
                        message=message,
                        raw=raw_line,
                        source=source,
                    )
                )

        if has_any_ts and len(files) > 1:
            min_ts = datetime.min.replace(tzinfo=UTC)
            entries.sort(key=lambda e: (e.timestamp is None, e.timestamp or min_ts))

        return entries[-max(1, query.lines) :]

    @staticmethod
    def _stat_file(path: Path) -> tuple[int | None, int]:
        try:
            st = path.stat()
            return st.st_ino, st.st_size
        except OSError:
            return None, 0

    async def fetch_logs(self, service_name: str, query: LogQuery) -> list[LogEntry]:
        files = await self._resolve_log_files(service_name)
        if not files:
            return []
        return self._lines_to_entries(files, query)

    async def stream_logs(self, service_name: str, query: LogQuery) -> AsyncIterator[LogEntry]:
        files = await self._resolve_log_files(service_name)
        if not files:
            return

        # Record initial offsets right before/around reading history so we don't miss lines.
        states: dict[Path, tuple[int | None, int]] = {
            path: self._stat_file(path) for path, _, _ in files
        }
        partial: dict[Path, bytes] = {path: b"" for path, _, _ in files}

        for entry in self._lines_to_entries(files, query):
            yield entry

        while True:
            await asyncio.sleep(self._poll_interval_sec)
            for path, source, default_level in files:
                inode, size = self._stat_file(path)
                if inode is None:
                    states[path] = (None, 0)
                    partial[path] = b""
                    continue

                prev_inode, offset = states[path]
                # Handle logrotate (inode changed) and `pm2 flush` truncation (size < offset).
                if prev_inode != inode or size < offset:
                    offset = 0
                    partial[path] = b""

                if size <= offset:
                    states[path] = (inode, size)
                    continue

                new_offset = offset
                chunks: list[bytes] = []
                try:
                    with path.open("rb") as fh:
                        fh.seek(offset)
                        while new_offset < size:
                            chunk = fh.read(min(_STREAM_READ_CHUNK_BYTES, size - new_offset))
                            if not chunk:
                                break
                            chunks.append(chunk)
                            new_offset += len(chunk)
                except OSError:
                    continue

                states[path] = (inode, new_offset)
                if not chunks:
                    continue

                data = partial[path] + b"".join(chunks)
                if data.endswith(b"\n"):
                    raw_lines = data.split(b"\n")[:-1]
                    partial[path] = b""
                else:
                    parts = data.split(b"\n")
                    raw_lines = parts[:-1]
                    partial[path] = parts[-1]

                for raw_bytes in raw_lines:
                    raw_line = raw_bytes.decode("utf-8", errors="replace").rstrip("\r")
                    ts, message = parse_log_line_timestamp(raw_line)
                    yield LogEntry(
                        timestamp=ts if ts is not None else datetime.now(UTC),
                        level=default_level,
                        message=message,
                        raw=raw_line,
                        source=source,
                    )

    async def close(self) -> None:
        procs = list(self._active_procs)
        self._active_procs.clear()
        if procs:
            await asyncio.gather(*(self._terminate_proc(p) for p in procs), return_exceptions=True)


def create_pm2_controller(cfg: ControllerConfig) -> PM2Controller:
    """Factory entry point for instantiating PM2Controller from ControllerConfig."""
    pm2_bin = str(cfg.options.get("pm2_bin", "pm2"))
    pm2_home_raw = cfg.options.get("pm2_home")
    pm2_home = str(Path(pm2_home_raw).expanduser()) if pm2_home_raw else None
    namespace_raw = cfg.options.get("namespace")
    namespace = str(namespace_raw).strip() if namespace_raw else None
    group_clusters = bool(cfg.options.get("group_clusters", True))
    poll_interval_raw = cfg.options.get("poll_interval_sec")
    poll_interval_sec = float(poll_interval_raw) if poll_interval_raw is not None else 0.25

    return PM2Controller(
        controller_id=cfg.id,
        display_name=cfg.display_name,
        read_only=bool(cfg.read_only) if cfg.read_only is not None else False,
        focus_patterns=cfg.focus_patterns,
        default_focus_only=cfg.default_focus_only,
        pm2_bin=pm2_bin,
        pm2_home=pm2_home,
        namespace=namespace,
        group_clusters=group_clusters,
        poll_interval_sec=poll_interval_sec,
    )
