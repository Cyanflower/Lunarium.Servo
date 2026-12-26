"""Unified Docker / Podman container controller conforming to ServiceController."""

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
from pathlib import Path
from typing import Any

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
from servo.parsers import strip_ansi

_SUPPORTED_ENGINES = {"docker", "podman"}
_ALLOWED_ACTIONS = {"start", "stop", "restart", "pause", "unpause", "kill"}
_SENSITIVE_LABEL_MARKERS = ("secret", "token", "password", "passwd", "api_key", "apikey")

_FRAC_SEC_RE = re.compile(r"(\.\d{6})\d+")
_LOG_TS_LINE_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2}))\s(?P<rest>.*)$"
)
_HUMAN_BYTES_RE = re.compile(
    r"^\s*(?P<num>\d+(?:\.\d+)?)\s*(?P<unit>TiB|GiB|MiB|KiB|TB|GB|MB|KB|B)?\s*$",
    re.IGNORECASE,
)
_BYTE_FACTORS: dict[str, float] = {
    "": 1.0,
    "b": 1.0,
    "kib": 1024.0,
    "mib": 1024.0**2,
    "gib": 1024.0**3,
    "tib": 1024.0**4,
    "kb": 1000.0,
    "mb": 1000.0**2,
    "gb": 1000.0**3,
    "tb": 1000.0**4,
}


def parse_json_objects(output: str) -> list[dict[str, Any]]:
    """Parse either a JSON array (Podman / inspect) or NDJSON lines (Docker ps/stats)."""
    clean = strip_ansi(output).strip()
    if not clean:
        return []

    try:
        parsed = json.loads(clean)
    except json.JSONDecodeError:
        parsed = None

    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    if isinstance(parsed, dict):
        return [parsed]

    items: list[dict[str, Any]] = []
    for line in clean.splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"无法解析容器 JSON 输出: {exc}") from exc
        if isinstance(obj, dict):
            items.append(obj)
        elif isinstance(obj, list):
            items.extend(elem for elem in obj if isinstance(elem, dict))
        else:
            raise RuntimeError("容器 JSON 输出包含非对象条目")
    return items


def parse_container_timestamp(raw: str | None) -> datetime | None:
    """Parse Docker/Podman RFC3339 timestamps (truncating 9-digit Go nanoseconds)."""
    if not raw:
        return None
    text = raw.strip()
    if not text or text.startswith("0001-01-01"):
        return None

    text = _FRAC_SEC_RE.sub(r"\1", text)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    elif re.search(r"[+-]\d{4}$", text):
        text = text[:-2] + ":" + text[-2:]

    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def parse_container_log_line(
    line: str,
    *,
    source: str,
    default_level: LogLevel,
) -> LogEntry:
    """Parse a line produced by `docker/podman logs --timestamps`."""
    match = _LOG_TS_LINE_RE.match(line)
    if match is not None:
        ts = parse_container_timestamp(match.group("ts"))
        if ts is not None:
            return LogEntry(
                timestamp=ts,
                level=default_level,
                message=match.group("rest"),
                raw=line,
                source=source,
            )
    return LogEntry(
        timestamp=None,
        level=default_level,
        message=line,
        raw=line,
        source=source,
    )


def parse_human_bytes(raw: str | None) -> int | None:
    """Parse Docker/Podman memory strings like '186.4MiB / 3.85GiB' into integer bytes."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text == "--":
        return None
    head = text.split("/", 1)[0].strip()
    match = _HUMAN_BYTES_RE.match(head)
    if match is None:
        return None
    value = float(match.group("num"))
    unit = (match.group("unit") or "").lower()
    return int(value * _BYTE_FACTORS[unit])


def parse_percent(raw: Any) -> float | None:
    """Parse numeric or percentage strings like '1.42%' into float."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).strip()
    if not text or text == "--":
        return None
    text = text.rstrip("%").strip()
    try:
        return float(text)
    except ValueError:
        return None


def parse_stats_map(output: str) -> dict[str, tuple[int | None, float | None]]:
    """Parse Docker/Podman `stats --no-stream` output into lookup keyed by name, id, and short id."""
    items = parse_json_objects(output)
    stats_map: dict[str, tuple[int | None, float | None]] = {}
    for item in items:
        raw_mem = item.get("MemUsage")
        if raw_mem is None:
            raw_mem = item.get("mem_usage")
        mem_bytes: int | None
        if isinstance(raw_mem, (int, float)) and not isinstance(raw_mem, bool):
            mem_bytes = int(raw_mem) if raw_mem >= 0 else None
        else:
            mem_bytes = parse_human_bytes(str(raw_mem) if raw_mem is not None else None)

        raw_cpu = item.get("CPUPerc")
        if raw_cpu is None:
            raw_cpu = item.get("cpu_percent")
        if raw_cpu is None:
            raw_cpu = item.get("cpu")
        cpu_pct = parse_percent(raw_cpu)

        entry = (mem_bytes, cpu_pct)
        raw_id = str(item.get("ID") or item.get("id") or "").strip()
        raw_name = str(item.get("Name") or item.get("name") or "").strip().lstrip("/")
        if raw_name:
            stats_map[raw_name] = entry
        if raw_id:
            stats_map[raw_id] = entry
            if len(raw_id) >= 12:
                stats_map[raw_id[:12]] = entry
    return stats_map


def map_container_status(state: dict[str, Any]) -> tuple[ServiceStatus, str]:
    """Map OCI/Docker/Podman State dict to normalized ServiceStatus and raw label."""
    status = str(state.get("Status") or "").strip().lower()
    exit_code = state.get("ExitCode")
    oom_killed = bool(state.get("OOMKilled", False))
    paused = bool(state.get("Paused", False))
    restarting = bool(state.get("Restarting", False))

    health_obj = state.get("Health")
    health_status = ""
    if isinstance(health_obj, dict):
        health_status = str(health_obj.get("Status") or "").strip().lower()

    if status == "running":
        if health_status == "unhealthy":
            return ServiceStatus.DEGRADED, "running (unhealthy)"
        if health_status == "starting":
            return ServiceStatus.STARTING, "running (starting)"
        if health_status == "healthy":
            return ServiceStatus.RUNNING, "running (healthy)"
        return ServiceStatus.RUNNING, "running"

    if status == "restarting" or restarting:
        return ServiceStatus.DEGRADED, "restarting"
    if status == "paused" or paused:
        return ServiceStatus.DEGRADED, "paused"
    if status == "removing":
        return ServiceStatus.STOPPING, "removing"
    if status in {"created", "configured", "initialized"}:
        return ServiceStatus.STOPPED, status
    if status == "dead":
        return ServiceStatus.FAILED, "dead"
    if status in {"exited", "stopped"}:
        if oom_killed:
            return ServiceStatus.FAILED, f"{status} (OOMKilled)"
        if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
            return ServiceStatus.FAILED, f"{status} ({exit_code})"
        if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code == 0:
            return ServiceStatus.STOPPED, f"{status} (0)"
        return ServiceStatus.STOPPED, status
    return ServiceStatus.UNKNOWN, status or "unknown"


def _parse_labels_value(raw: Any) -> dict[str, str]:
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    if isinstance(raw, str) and raw.strip():
        labels: dict[str, str] = {}
        for pair in raw.split(","):
            key, sep, val = pair.partition("=")
            if sep and key.strip():
                labels[key.strip()] = val.strip()
        return labels
    return {}


def extract_ps_container_id_and_name(item: dict[str, Any]) -> tuple[str, str, dict[str, str]]:
    """Extract (container_id, normalized_name, labels_dict) from Docker or Podman `ps` row."""
    cid = str(item.get("ID") or item.get("Id") or "").strip()
    raw_names = item.get("Names")
    name = ""
    if isinstance(raw_names, list):
        for candidate in raw_names:
            text = str(candidate).strip().lstrip("/")
            if text:
                name = text
                break
    elif isinstance(raw_names, str) and raw_names.strip():
        name = raw_names.split(",", 1)[0].strip().lstrip("/")

    if not name:
        name = cid[:12] if cid else "unknown"

    labels = _parse_labels_value(item.get("Labels"))
    return cid, name, labels


def _is_sensitive_label(key: str) -> bool:
    lowered = key.lower()
    return any(marker in lowered for marker in _SENSITIVE_LABEL_MARKERS)


def _format_ports(ports_obj: Any) -> dict[str, list[str]]:
    if not isinstance(ports_obj, dict):
        return {}
    cleaned: dict[str, list[str]] = {}
    for container_port, bindings in ports_obj.items():
        if not bindings:
            continue
        formatted: list[str] = []
        if isinstance(bindings, list):
            for bind in bindings:
                if not isinstance(bind, dict):
                    continue
                host_ip = str(bind.get("HostIp") or "")
                host_port = str(bind.get("HostPort") or "")
                if host_ip and host_port:
                    formatted.append(f"{host_ip}:{host_port}")
                elif host_port:
                    formatted.append(host_port)
        if formatted:
            cleaned[str(container_port)] = formatted
    return cleaned


def _format_ports_summary(ports_obj: Any) -> str:
    cleaned = _format_ports(ports_obj)
    if not cleaned:
        return "-"
    parts = [f"{', '.join(binds)}->{cport}" for cport, binds in cleaned.items()]
    return ", ".join(parts)


def sanitize_container_config(
    info: dict[str, Any],
    *,
    engine: str,
    name: str,
) -> ConfigDocument:
    """Build a sanitized JSON inspect snapshot — NEVER include Config.Env values."""
    state_raw = info.get("State") if isinstance(info.get("State"), dict) else {}
    config_raw = info.get("Config") if isinstance(info.get("Config"), dict) else {}
    host_cfg = info.get("HostConfig") if isinstance(info.get("HostConfig"), dict) else {}
    net_settings = info.get("NetworkSettings") if isinstance(info.get("NetworkSettings"), dict) else {}

    health_obj = state_raw.get("Health")
    health_status = (
        str(health_obj.get("Status")) if isinstance(health_obj, dict) and health_obj.get("Status") else None
    )

    env_keys: list[str] = []
    raw_env = config_raw.get("Env")
    if isinstance(raw_env, list):
        for entry in raw_env:
            if isinstance(entry, str) and entry:
                env_keys.append(entry.split("=", 1)[0])
        env_keys = sorted(set(env_keys))

    mounts: list[dict[str, Any]] = []
    raw_mounts = info.get("Mounts")
    if isinstance(raw_mounts, list):
        for m in raw_mounts:
            if isinstance(m, dict):
                mounts.append(
                    {
                        "Type": m.get("Type"),
                        "Source": m.get("Source"),
                        "Destination": m.get("Destination"),
                        "RW": m.get("RW"),
                    }
                )

    networks: dict[str, str] = {}
    raw_networks = net_settings.get("Networks")
    if isinstance(raw_networks, dict):
        for net_name, net_body in raw_networks.items():
            if isinstance(net_body, dict):
                networks[str(net_name)] = str(net_body.get("IPAddress") or "")

    labels: dict[str, str] = {}
    raw_labels = config_raw.get("Labels")
    if isinstance(raw_labels, dict):
        for k, v in raw_labels.items():
            key_str = str(k)
            if not _is_sensitive_label(key_str):
                labels[key_str] = str(v)

    cid = str(info.get("Id") or info.get("ID") or "")
    snapshot: dict[str, Any] = {
        "Name": name,
        "Id": cid[:12] if cid else "",
        "Image": config_raw.get("Image") or info.get("ImageName") or "",
        "Created": info.get("Created"),
        "State": {
            "Status": state_raw.get("Status"),
            "Running": state_raw.get("Running"),
            "Paused": state_raw.get("Paused"),
            "Restarting": state_raw.get("Restarting"),
            "OOMKilled": state_raw.get("OOMKilled"),
            "ExitCode": state_raw.get("ExitCode"),
            "Health": health_status,
        },
        "RestartCount": info.get("RestartCount"),
        "RestartPolicy": host_cfg.get("RestartPolicy"),
        "Entrypoint": config_raw.get("Entrypoint"),
        "Cmd": config_raw.get("Cmd"),
        "WorkingDir": config_raw.get("WorkingDir"),
        "User": config_raw.get("User"),
        "StopSignal": config_raw.get("StopSignal"),
        "StopTimeout": config_raw.get("StopTimeout"),
        "EnvKeys": env_keys,
        "Ports": _format_ports(net_settings.get("Ports")),
        "Mounts": mounts,
        "Networks": networks,
        "Labels": labels,
    }

    return ConfigDocument(
        path=f"{engine}://{name} (sanitized inspect)",
        content=json.dumps(snapshot, indent=2, ensure_ascii=False),
        syntax="json",
        editable=False,
    )


def _matches_any_pattern(name: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


def _is_bin_executable(bin_path: str) -> bool:
    if shutil.which(bin_path) is not None:
        return True
    candidate = Path(bin_path)
    return candidate.is_file() and os.access(candidate, os.X_OK)


def _compose_project_of(labels: dict[str, str]) -> str | None:
    return labels.get("com.docker.compose.project") or labels.get("io.podman.compose.project")


class ContainerController:
    """ServiceController implementation backed by Docker or Podman CLI."""

    def __init__(
        self,
        *,
        controller_id: str,
        engine: str = "docker",
        display_name: str | None = None,
        read_only: bool = False,
        focus_patterns: list[str] | None = None,
        default_focus_only: bool = True,
        bin_path: str | None = None,
        host: str | None = None,
        compose_project: str | None = None,
        include_stopped: bool = True,
        include_stats: bool = True,
        stats_ttl_sec: float = 6.0,
    ) -> None:
        normalized_engine = engine.strip().lower()
        if normalized_engine not in _SUPPORTED_ENGINES:
            raise ConfigError(
                f"不支持的容器引擎 engine={engine!r} (可选 'docker' 或 'podman')"
            )

        self.id = controller_id
        self.engine = normalized_engine
        self.type_name = normalized_engine
        self.display_name = display_name or normalized_engine
        self.read_only = read_only
        self.focus_patterns = list(focus_patterns or [])
        self.default_focus_only = default_focus_only
        self._bin = bin_path or normalized_engine
        self._host = host
        self.compose_project = compose_project
        self.include_stopped = include_stopped
        self.include_stats = include_stats
        self._stats_ttl_sec = max(0.0, stats_ttl_sec)
        self._stats_cache: dict[str, tuple[int | None, float | None]] = {}
        self._stats_cache_ts: float = 0.0
        self._active_procs: set[asyncio.subprocess.Process] = set()

        caps = (
            ControllerCapability.FOLLOW_LOGS
            | ControllerCapability.LEVEL_FILTER
            | ControllerCapability.SINCE_FILTER
            | ControllerCapability.CURRENT_RUN_LOGS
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
            )
        self.capabilities = caps

    def _build_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["NO_COLOR"] = "1"
        if self._host:
            key = "DOCKER_HOST" if self.engine == "docker" else "CONTAINER_HOST"
            env[key] = self._host
        return env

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
        if not _is_bin_executable(self._bin):
            return ProbeResult(available=False, detail=f"未找到 {self._bin}")

        rc, out, err, _ = await self._run_cmd(
            [self._bin, "version", "--format", "json"],
            timeout_sec=5.0,
        )
        if rc != 0:
            detail = strip_ansi(err or out).strip() or f"{self.engine} 不可用 (rc={rc})"
            return ProbeResult(available=False, detail=detail)

        try:
            payload = json.loads(strip_ansi(out))
        except json.JSONDecodeError:
            payload = {}

        if not isinstance(payload, dict):
            payload = {}

        server = payload.get("Server") if isinstance(payload.get("Server"), dict) else None
        client = payload.get("Client") if isinstance(payload.get("Client"), dict) else None

        if self.engine == "docker" and not server:
            detail = strip_ansi(err).strip() or "Docker daemon 不可达或无访问权限"
            return ProbeResult(available=False, detail=detail)

        ver = ""
        if server and server.get("Version"):
            ver = str(server["Version"])
        elif client and client.get("Version"):
            ver = str(client["Version"])

        return ProbeResult(
            available=True,
            detail="ok",
            version=f"{self.engine} {ver}".strip(),
        )

    async def _discover_containers(self, *, include_all: bool) -> list[tuple[str, str]]:
        fmt = "{{json .}}" if self.engine == "docker" else "json"
        args = [self._bin, "ps"]
        if self.include_stopped:
            args.append("-a")
        args.extend(["--no-trunc", "--format", fmt])

        rc, out, err, _ = await self._run_cmd(args, timeout_sec=10.0)
        if rc != 0:
            raise RuntimeError(strip_ansi(err or out).strip() or f"{self.engine} ps 失败 (rc={rc})")

        rows = parse_json_objects(out)
        discovered: list[tuple[str, str]] = []
        seen_ids: set[str] = set()
        seen_names: set[str] = set()

        for row in rows:
            cid, name, labels = extract_ps_container_id_and_name(row)
            if (
                self.compose_project is not None
                and _compose_project_of(labels) != self.compose_project
            ):
                continue
            if (
                not include_all
                and self.default_focus_only
                and self.focus_patterns
                and not _matches_any_pattern(name, self.focus_patterns)
            ):
                continue
            if (cid and cid in seen_ids) or name in seen_names:
                continue
            if cid:
                seen_ids.add(cid)
            seen_names.add(name)
            discovered.append((cid or name, name))

        return discovered

    async def _inspect_targets(self, targets: list[str]) -> list[dict[str, Any]]:
        if not targets:
            return []

        chunk_size = 60
        chunks = [targets[i : i + chunk_size] for i in range(0, len(targets), chunk_size)]

        async def _run_chunk(chunk: list[str]) -> list[dict[str, Any]]:
            rc, out, err, _ = await self._run_cmd(
                [self._bin, "inspect", *chunk],
                timeout_sec=15.0,
            )
            if rc != 0:
                raise RuntimeError(
                    strip_ansi(err or out).strip() or f"{self.engine} inspect 失败 (rc={rc})"
                )
            return parse_json_objects(out)

        nested = await asyncio.gather(*(_run_chunk(c) for c in chunks))
        return [item for group in nested for item in group]

    async def _get_stats_cached(
        self,
        running_ids: list[str],
    ) -> dict[str, tuple[int | None, float | None]]:
        if not self.include_stats or not running_ids:
            return {}

        now = time.monotonic()
        cache_fresh = (
            self._stats_cache_ts > 0
            and (now - self._stats_cache_ts) < self._stats_ttl_sec
            and all(cid in self._stats_cache or cid[:12] in self._stats_cache for cid in running_ids)
        )
        if cache_fresh:
            return self._stats_cache

        fmt = "{{json .}}" if self.engine == "docker" else "json"
        args = [self._bin, "stats", "--no-stream", "--no-trunc", "--format", fmt, *running_ids]
        rc, out, _, _ = await self._run_cmd(args, timeout_sec=4.0)
        if rc != 0:
            # Degrade gracefully without breaking container listing.
            return self._stats_cache

        try:
            self._stats_cache = parse_stats_map(out)
            self._stats_cache_ts = time.monotonic()
        except RuntimeError:
            return self._stats_cache
        return self._stats_cache

    @staticmethod
    def _lookup_stats(
        stats_map: dict[str, tuple[int | None, float | None]],
        name: str,
        cid: str,
    ) -> tuple[int | None, float | None]:
        if name in stats_map:
            return stats_map[name]
        if cid and cid in stats_map:
            return stats_map[cid]
        if cid and len(cid) >= 12 and cid[:12] in stats_map:
            return stats_map[cid[:12]]
        return None, None

    def _inspect_to_summary(
        self,
        info: dict[str, Any],
        *,
        fallback_name: str,
        stats_map: dict[str, tuple[int | None, float | None]],
    ) -> ServiceSummary:
        raw_name = str(info.get("Name") or "").strip().lstrip("/")
        name = raw_name or fallback_name
        cid = str(info.get("Id") or info.get("ID") or "").strip()
        state = info.get("State") if isinstance(info.get("State"), dict) else {}
        config = info.get("Config") if isinstance(info.get("Config"), dict) else {}
        host_cfg = info.get("HostConfig") if isinstance(info.get("HostConfig"), dict) else {}

        status, raw_status = map_container_status(state)
        is_running = status in {ServiceStatus.RUNNING, ServiceStatus.STARTING} or raw_status.startswith(
            "running"
        )

        pid_raw = state.get("Pid")
        pid = (
            int(pid_raw)
            if is_running and isinstance(pid_raw, int) and not isinstance(pid_raw, bool) and pid_raw > 0
            else None
        )

        raw_started_at = str(state.get("StartedAt") or "").strip() if is_running else ""
        started_at = parse_container_timestamp(raw_started_at) if raw_started_at else None
        invocation_id = raw_started_at if is_running and started_at is not None else None

        restart_count_raw = info.get("RestartCount")
        restarts = (
            int(restart_count_raw)
            if isinstance(restart_count_raw, int) and not isinstance(restart_count_raw, bool)
            else None
        )

        mem_bytes, cpu_pct = (
            self._lookup_stats(stats_map, name, cid) if is_running else (None, None)
        )

        policy_obj = host_cfg.get("RestartPolicy")
        policy_name = (
            str(policy_obj.get("Name") or "").strip().lower()
            if isinstance(policy_obj, dict)
            else ""
        )
        enabled: bool | None
        if policy_name in {"always", "unless-stopped"}:
            enabled = True
        elif policy_name in {"", "no"}:
            enabled = False
        else:
            enabled = None

        stop_timeout_raw = config.get("StopTimeout")
        if (
            isinstance(stop_timeout_raw, (int, float))
            and not isinstance(stop_timeout_raw, bool)
            and stop_timeout_raw > 0
        ):
            stop_timeout_sec = float(stop_timeout_raw)
        else:
            stop_timeout_sec = 10.0

        image = str(config.get("Image") or info.get("ImageName") or "")
        return ServiceSummary(
            ref=ServiceRef(controller_id=self.id, name=name),
            status=status,
            raw_status=raw_status,
            description=image,
            pid=pid,
            started_at=started_at,
            restarts=restarts,
            memory_bytes=mem_bytes,
            cpu_percent=cpu_pct,
            enabled=enabled,
            invocation_id=invocation_id,
            stop_timeout_sec=stop_timeout_sec,
            load_state=self.engine,
        )

    async def list_services(self, *, include_all: bool = False) -> list[ServiceSummary]:
        discovered = await self._discover_containers(include_all=include_all)
        if not discovered:
            return []

        name_by_target = dict(discovered)
        targets = [cid for cid, _ in discovered]
        inspected = await self._inspect_targets(targets)

        running_ids: list[str] = []
        for info in inspected:
            state = info.get("State") if isinstance(info.get("State"), dict) else {}
            status, raw_status = map_container_status(state)
            if status in {ServiceStatus.RUNNING, ServiceStatus.STARTING} or raw_status.startswith(
                "running"
            ):
                cid = str(info.get("Id") or info.get("ID") or "").strip()
                if cid:
                    running_ids.append(cid)

        stats_map = await self._get_stats_cached(running_ids)

        summaries: list[ServiceSummary] = []
        seen: set[str] = set()
        for info in inspected:
            cid = str(info.get("Id") or info.get("ID") or "").strip()
            fallback_name = name_by_target.get(cid, cid[:12] if cid else "unknown")
            summary = self._inspect_to_summary(info, fallback_name=fallback_name, stats_map=stats_map)
            if summary.ref.name in seen:
                continue
            seen.add(summary.ref.name)
            summaries.append(summary)
        return summaries

    async def get_detail(self, service_name: str) -> ServiceDetail:
        inspected = await self._inspect_targets([service_name])
        if not inspected:
            raise RuntimeError(f"未找到容器: {service_name}")

        info = inspected[0]
        cid = str(info.get("Id") or info.get("ID") or "").strip()
        stats_map = self._stats_cache
        summary = self._inspect_to_summary(info, fallback_name=service_name, stats_map=stats_map)

        state = info.get("State") if isinstance(info.get("State"), dict) else {}
        config = info.get("Config") if isinstance(info.get("Config"), dict) else {}
        host_cfg = info.get("HostConfig") if isinstance(info.get("HostConfig"), dict) else {}
        net_settings = info.get("NetworkSettings") if isinstance(info.get("NetworkSettings"), dict) else {}
        labels = config.get("Labels") if isinstance(config.get("Labels"), dict) else {}

        health_obj = state.get("Health")
        health_status = (
            str(health_obj.get("Status") or "")
            if isinstance(health_obj, dict)
            else ""
        )
        policy_obj = host_cfg.get("RestartPolicy")
        policy_name = (
            str(policy_obj.get("Name") or "no")
            if isinstance(policy_obj, dict)
            else "no"
        )

        cmd_parts: list[str] = []
        if isinstance(config.get("Entrypoint"), list):
            cmd_parts.extend(str(p) for p in config["Entrypoint"])
        if isinstance(config.get("Cmd"), list):
            cmd_parts.extend(str(p) for p in config["Cmd"])
        command_str = " ".join(cmd_parts) if cmd_parts else "-"

        raw_networks = net_settings.get("Networks")
        networks_str = (
            ", ".join(
                f"{n} ({b.get('IPAddress')})" if isinstance(b, dict) and b.get("IPAddress") else str(n)
                for n, b in raw_networks.items()
            )
            if isinstance(raw_networks, dict) and raw_networks
            else "-"
        )

        kv: list[tuple[str, str]] = [
            ("Name", summary.ref.name),
            ("Engine", self.engine),
            ("ContainerID", cid[:12] if cid else "-"),
            ("Image", summary.description or "-"),
            ("State", summary.raw_status),
        ]
        if health_status:
            kv.append(("Health", health_status))
        kv.extend(
            [
                ("PID", str(summary.pid or "-")),
                ("ExitCode", str(state.get("ExitCode", "-"))),
            ]
        )
        if state.get("OOMKilled"):
            kv.append(("OOMKilled", "true"))
        kv.extend(
            [
                ("RestartPolicy", policy_name),
                ("RestartCount", str(summary.restarts if summary.restarts is not None else "-")),
                ("StopTimeout", f"{summary.stop_timeout_sec:.0f}s" if summary.stop_timeout_sec else "-"),
                ("WorkingDir", str(config.get("WorkingDir") or "-")),
                ("User", str(config.get("User") or "-")),
                ("Command", command_str),
                ("Ports", _format_ports_summary(net_settings.get("Ports"))),
                ("Networks", networks_str),
            ]
        )
        compose_proj = _compose_project_of({str(k): str(v) for k, v in labels.items()})
        if compose_proj:
            kv.append(("ComposeProject", compose_proj))
        kv.append(("StartedAt", str(state.get("StartedAt") or "-")))

        return ServiceDetail(
            summary=summary,
            properties=kv,
            config_path=f"{self.engine}://{summary.ref.name}",
        )

    async def get_config(self, service_name: str) -> ConfigDocument | None:
        try:
            inspected = await self._inspect_targets([service_name])
        except RuntimeError:
            return None
        if not inspected:
            return None
        return sanitize_container_config(inspected[0], engine=self.engine, name=service_name)

    def get_actions(self, service: ServiceSummary | None = None) -> list[ActionDef]:
        if service is None:
            return []

        actions = [
            ActionDef(
                id="restart",
                label="Restart",
                scope=ActionScope.SERVICE,
                danger=DangerLevel.CONFIRM,
                shortcut="r",
                description="重启容器",
            ),
            ActionDef(
                id="start",
                label="Start",
                scope=ActionScope.SERVICE,
                danger=DangerLevel.SAFE,
                shortcut="s",
                description="启动容器",
            ),
            ActionDef(
                id="stop",
                label="Stop",
                scope=ActionScope.SERVICE,
                danger=DangerLevel.CONFIRM,
                shortcut="x",
                description="优雅停止容器",
            ),
        ]
        if service.raw_status.startswith("paused"):
            actions.append(
                ActionDef(
                    id="unpause",
                    label="Unpause",
                    scope=ActionScope.SERVICE,
                    danger=DangerLevel.SAFE,
                    description="恢复已暂停容器",
                )
            )
        elif service.status is ServiceStatus.RUNNING or service.raw_status.startswith("running"):
            actions.append(
                ActionDef(
                    id="pause",
                    label="Pause",
                    scope=ActionScope.SERVICE,
                    danger=DangerLevel.CONFIRM,
                    description="暂停容器进程",
                )
            )
        actions.append(
            ActionDef(
                id="kill",
                label="Force Kill",
                scope=ActionScope.SERVICE,
                danger=DangerLevel.STRICT,
                description="向容器发送 SIGKILL 强制终止",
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
        if action_id not in _ALLOWED_ACTIONS:
            return ActionResult(ok=False, message=f"不支持的动作: {action_id}", exit_code=2)
        if not service_name:
            return ActionResult(ok=False, message=f"{action_id} 缺少容器名称", exit_code=2)

        effective_timeout = timeout_sec if timeout_sec is not None else 60.0
        rc, out, err, elapsed = await self._run_cmd(
            [self._bin, action_id, service_name],
            timeout_sec=effective_timeout,
        )
        ok = rc == 0
        if ok:
            msg = f"{action_id} 完成 ({elapsed:.1f}s)"
        else:
            msg = strip_ansi(err).strip() or strip_ansi(out).strip() or f"{action_id} 失败 (rc={rc})"

        return ActionResult(
            ok=ok,
            message=msg,
            exit_code=rc,
            duration_sec=elapsed,
            stdout=out,
            stderr=err,
        )

    def _build_logs_args(
        self,
        service_name: str,
        query: LogQuery,
        *,
        follow: bool,
    ) -> list[str]:
        args = [self._bin, "logs", "--timestamps", "--tail", str(max(1, query.lines))]

        if query.time_range is LogTimeRange.CURRENT_RUN and query.invocation_id:
            args.extend(["--since", query.invocation_id])
        elif query.time_range is LogTimeRange.MIN_15:
            args.extend(["--since", "15m"])
        elif query.time_range is LogTimeRange.HOUR_1:
            args.extend(["--since", "1h"])
        elif query.time_range is LogTimeRange.HOUR_6:
            args.extend(["--since", "6h"])
        elif query.time_range is LogTimeRange.TODAY:
            local_tz = datetime.now().astimezone().tzinfo or UTC
            midnight = datetime.now(local_tz).replace(hour=0, minute=0, second=0, microsecond=0)
            since_iso = midnight.astimezone(UTC).isoformat().replace("+00:00", "Z")
            args.extend(["--since", since_iso])

        if follow:
            args.append("-f")
        args.append(service_name)
        return args

    async def fetch_logs(self, service_name: str, query: LogQuery) -> list[LogEntry]:
        args = self._build_logs_args(service_name, query, follow=False)
        rc, out, err, _ = await self._run_cmd(args, timeout_sec=15.0)
        if rc != 0 and not out.strip():
            raise RuntimeError(strip_ansi(err).strip() or f"{self.engine} logs 失败 (rc={rc})")

        entries: list[LogEntry] = []
        for line in out.splitlines():
            entries.append(
                parse_container_log_line(line, source="stdout", default_level=LogLevel.INFO)
            )
        for line in err.splitlines():
            entries.append(
                parse_container_log_line(line, source="stderr", default_level=LogLevel.ERROR)
            )

        min_ts = datetime.min.replace(tzinfo=UTC)
        entries.sort(key=lambda e: (e.timestamp is None, e.timestamp or min_ts))
        return entries[-max(1, query.lines) :]

    async def stream_logs(self, service_name: str, query: LogQuery) -> AsyncIterator[LogEntry]:
        args = self._build_logs_args(service_name, query, follow=True)
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._build_env(),
        )
        self._active_procs.add(proc)
        queue: asyncio.Queue[LogEntry | None] = asyncio.Queue(maxsize=512)

        async def _pump(
            stream: asyncio.StreamReader | None,
            source: str,
            default_level: LogLevel,
        ) -> None:
            try:
                if stream is None:
                    return
                while True:
                    raw = await stream.readline()
                    if not raw:
                        break
                    text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    entry = parse_container_log_line(
                        text,
                        source=source,
                        default_level=default_level,
                    )
                    await queue.put(entry)
            finally:
                await queue.put(None)

        readers = [
            asyncio.create_task(_pump(proc.stdout, "stdout", LogLevel.INFO)),
            asyncio.create_task(_pump(proc.stderr, "stderr", LogLevel.ERROR)),
        ]
        eof_count = 0
        try:
            while eof_count < len(readers):
                item = await queue.get()
                if item is None:
                    eof_count += 1
                    continue
                yield item
        finally:
            for task in readers:
                task.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
            self._active_procs.discard(proc)
            await self._terminate_proc(proc)

    async def close(self) -> None:
        procs = list(self._active_procs)
        self._active_procs.clear()
        if procs:
            await asyncio.gather(*(self._terminate_proc(p) for p in procs), return_exceptions=True)


def create_container_controller(
    cfg: ControllerConfig,
    *,
    default_engine: str | None = None,
) -> ContainerController:
    """Factory entry point for instantiating ContainerController from ControllerConfig."""
    engine_raw = cfg.options.get("engine") or default_engine or cfg.type
    engine = str(engine_raw).strip().lower()
    bin_raw = cfg.options.get("bin_path")
    bin_path = str(bin_raw).strip() if bin_raw else None
    host_raw = cfg.options.get("host")
    host = str(host_raw).strip() if host_raw else None
    project_raw = cfg.options.get("compose_project")
    compose_project = str(project_raw).strip() if project_raw else None
    include_stopped = bool(cfg.options.get("include_stopped", True))
    include_stats = bool(cfg.options.get("include_stats", True))
    stats_ttl_raw = cfg.options.get("stats_ttl_sec")
    stats_ttl_sec = float(stats_ttl_raw) if stats_ttl_raw is not None else 6.0

    return ContainerController(
        controller_id=cfg.id,
        engine=engine,
        display_name=cfg.display_name,
        read_only=bool(cfg.read_only) if cfg.read_only is not None else False,
        focus_patterns=cfg.focus_patterns,
        default_focus_only=cfg.default_focus_only,
        bin_path=bin_path,
        host=host,
        compose_project=compose_project,
        include_stopped=include_stopped,
        include_stats=include_stats,
        stats_ttl_sec=stats_ttl_sec,
    )


def create_docker_controller(cfg: ControllerConfig) -> ContainerController:
    """Factory entry point for Docker."""
    return create_container_controller(cfg, default_engine="docker")


def create_podman_controller(cfg: ControllerConfig) -> ContainerController:
    """Factory entry point for Podman."""
    return create_container_controller(cfg, default_engine="podman")
