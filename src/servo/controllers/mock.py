"""Realistic in-memory MockController for local development, demos, and automated tests."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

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


@dataclass(slots=True)
class _MockUnit:
    name: str
    description: str
    status: ServiceStatus
    raw_status: str
    pid: int | None
    restarts: int
    memory_bytes: int
    enabled: bool
    exec_start: str
    config_text: str
    stop_delay_sec: float = 1.2
    start_delay_sec: float = 0.8
    ready_message: str | None = None
    invocation_id: str = field(default_factory=lambda: secrets.token_hex(16))
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC) - timedelta(hours=5))
    logs: deque[LogEntry] = field(default_factory=lambda: deque(maxlen=2000))
    focused: bool = True


class MockController:
    """Simulates either a systemd-like or pm2-like controller with streaming logs and async actions."""

    type_name = "mock"

    def __init__(
        self,
        *,
        controller_id: str = "mock-systemd",
        flavor: str = "systemd",
        display_name: str | None = None,
        read_only: bool = False,
        action_speed: float = 1.0,
    ) -> None:
        self.id = controller_id
        self.flavor = flavor
        self.display_name = display_name or (
            "systemd --user (mock)" if flavor == "systemd" else "pm2 (mock)"
        )
        self.read_only = read_only
        self._action_speed = max(0.01, action_speed)
        self._next_pid = 42000
        self._units: dict[str, _MockUnit] = {}
        self._subscribers: dict[str, set[asyncio.Queue[LogEntry]]] = {}

        if flavor == "pm2":
            self.capabilities = (
                ControllerCapability.START
                | ControllerCapability.STOP
                | ControllerCapability.RESTART
                | ControllerCapability.RELOAD
                | ControllerCapability.FOLLOW_LOGS
                | ControllerCapability.VIEW_CONFIG
                | ControllerCapability.METRICS_MEMORY
                | ControllerCapability.RESTART_COUNT
            )
            self._seed_pm2_units()
        else:
            self.capabilities = (
                ControllerCapability.START
                | ControllerCapability.STOP
                | ControllerCapability.RESTART
                | ControllerCapability.RELOAD
                | ControllerCapability.FOLLOW_LOGS
                | ControllerCapability.LEVEL_FILTER
                | ControllerCapability.SINCE_FILTER
                | ControllerCapability.CURRENT_RUN_LOGS
                | ControllerCapability.VIEW_CONFIG
                | ControllerCapability.ENABLE_DISABLE
                | ControllerCapability.DAEMON_RELOAD
                | ControllerCapability.RESET_FAILED
                | ControllerCapability.METRICS_MEMORY
                | ControllerCapability.RESTART_COUNT
            )
            self._seed_systemd_units()

    def _seed_systemd_units(self) -> None:
        now = datetime.now(UTC)
        archive = _MockUnit(
            name="lunariumbot-archive.service",
            description="Lunarium Archive Discord Bot",
            status=ServiceStatus.RUNNING,
            raw_status="active (running)",
            pid=18421,
            restarts=0,
            memory_bytes=186 * 1024 * 1024,
            enabled=True,
            exec_start="/home/cyanflower/services/Lunarium.Bot/Lunarium.Bot.Archive/Lunarium.Bot.Archive",
            stop_delay_sec=1.6,
            start_delay_sec=1.0,
            ready_message="[INF] [Archive] 🎉 Bot 已就绪 (Guilds=4, Shard=0)",
            config_text=(
                "# /home/cyanflower/.config/systemd/user/lunariumbot-archive.service\n"
                "[Unit]\n"
                "Description=Lunarium Archive Discord Bot\n"
                "After=network-online.target LunariumBot.NET.DB.service\n\n"
                "[Service]\n"
                "Type=simple\n"
                "WorkingDirectory=/home/cyanflower/services/Lunarium.Bot/Lunarium.Bot.Archive\n"
                "ExecStart=/home/cyanflower/services/Lunarium.Bot/Lunarium.Bot.Archive/Lunarium.Bot.Archive\n"
                "Restart=always\n"
                "RestartSec=10\n"
                "TimeoutStopSec=150\n\n"
                "[Install]\n"
                "WantedBy=default.target\n"
            ),
        )
        self._append_seed_logs(
            archive,
            [
                (now - timedelta(minutes=12), LogLevel.INFO, "[INF] [Archive] 正在加载 appsettings.json"),
                (now - timedelta(minutes=11), LogLevel.INFO, "[INF] [Archive] PostgreSQL 连接池初始化完成"),
                (now - timedelta(minutes=10), LogLevel.INFO, "[INF] [Archive] 🎉 Bot 已就绪 (Guilds=4, Shard=0)"),
                (now - timedelta(minutes=4), LogLevel.INFO, "[WRN] [Archive] Discord Gateway 心跳延迟 312ms"),
                (now - timedelta(minutes=1), LogLevel.INFO, "[INF] [Archive] 定时归档检查完成: 0 条待处理"),
            ],
        )

        ticket = _MockUnit(
            name="lunariumbot-ticket.service",
            description="Lunarium Ticket Discord Bot",
            status=ServiceStatus.RUNNING,
            raw_status="active (running)",
            pid=18499,
            restarts=1,
            memory_bytes=142 * 1024 * 1024,
            enabled=True,
            exec_start="/home/cyanflower/services/Lunarium.Bot/Lunarium.Bot.Ticket/Lunarium.Bot.Ticket",
            stop_delay_sec=1.2,
            start_delay_sec=0.8,
            ready_message="[INF] [Ticket] 🎉 Bot 已就绪",
            config_text=(
                "# /home/cyanflower/.config/systemd/user/lunariumbot-ticket.service\n"
                "[Unit]\n"
                "Description=Lunarium Ticket Discord Bot\n\n"
                "[Service]\n"
                "ExecStart=/home/cyanflower/services/Lunarium.Bot/Lunarium.Bot.Ticket/Lunarium.Bot.Ticket\n"
                "Restart=always\n"
                "TimeoutStopSec=150\n"
            ),
        )
        self._append_seed_logs(
            ticket,
            [
                (now - timedelta(minutes=9), LogLevel.INFO, "[INF] [Ticket] 🎉 Bot 已就绪"),
                (now - timedelta(minutes=3), LogLevel.INFO, "[ERR] [Ticket] 临时 RPC 响应超时，已自动重试成功"),
            ],
        )

        datacenter = _MockUnit(
            name="lunariumbot-datacenter.service",
            description="Lunarium DataCenter RPC Hub",
            status=ServiceStatus.RUNNING,
            raw_status="active (running)",
            pid=18305,
            restarts=0,
            memory_bytes=210 * 1024 * 1024,
            enabled=True,
            exec_start="/home/cyanflower/services/Lunarium.Bot/Lunarium.Bot.DataCenter/Lunarium.Bot.DataCenter",
            stop_delay_sec=1.0,
            start_delay_sec=0.7,
            ready_message="[INF] [DataCenter] Listener started on 127.0.0.1:5051",
            config_text=(
                "# /home/cyanflower/.config/systemd/user/lunariumbot-datacenter.service\n"
                "[Unit]\n"
                "Description=Lunarium DataCenter RPC Hub\n\n"
                "[Service]\n"
                "ExecStart=/home/cyanflower/services/Lunarium.Bot/Lunarium.Bot.DataCenter/Lunarium.Bot.DataCenter\n"
                "Restart=always\n"
                "TimeoutStopSec=150\n"
            ),
        )
        self._append_seed_logs(
            datacenter,
            [
                (now - timedelta(minutes=20), LogLevel.INFO, "[INF] [DataCenter] Listener started on 127.0.0.1:5051"),
                (now - timedelta(minutes=2), LogLevel.INFO, "[DBG] [DataCenter] Health probe OK"),
            ],
        )

        db = _MockUnit(
            name="LunariumBot.NET.DB.service",
            description="Lunarium PostgreSQL User Container",
            status=ServiceStatus.RUNNING,
            raw_status="active (running)",
            pid=17001,
            restarts=0,
            memory_bytes=512 * 1024 * 1024,
            enabled=True,
            exec_start="/usr/bin/podman start -a lunarium-postgres",
            stop_delay_sec=1.5,
            start_delay_sec=1.0,
            ready_message="database system is ready to accept connections",
            config_text=(
                "# /home/cyanflower/.config/systemd/user/LunariumBot.NET.DB.service\n"
                "[Unit]\n"
                "Description=Lunarium PostgreSQL User Container\n\n"
                "[Service]\n"
                "ExecStart=/usr/bin/podman start -a lunarium-postgres\n"
                "Restart=on-failure\n"
            ),
        )
        self._append_seed_logs(
            db,
            [
                (now - timedelta(hours=3), LogLevel.INFO, "LOG: database system is ready to accept connections"),
                (now - timedelta(minutes=5), LogLevel.INFO, "LOG: checkpoint complete: wrote 42 buffers"),
            ],
        )

        bg_noise = _MockUnit(
            name="gpg-agent.service",
            description="GnuPG cryptographic agent (unfocused example)",
            status=ServiceStatus.RUNNING,
            raw_status="active (running)",
            pid=1011,
            restarts=0,
            memory_bytes=8 * 1024 * 1024,
            enabled=True,
            exec_start="/usr/bin/gpg-agent --supervised",
            config_text="# /usr/lib/systemd/user/gpg-agent.service\n[Unit]\nDescription=GnuPG agent\n",
            focused=False,
        )

        for u in (archive, ticket, datacenter, db, bg_noise):
            self._units[u.name] = u

    def _seed_pm2_units(self) -> None:
        now = datetime.now(UTC)
        web = _MockUnit(
            name="web-dashboard",
            description="PM2 Node Web Dashboard (cluster x2)",
            status=ServiceStatus.RUNNING,
            raw_status="online",
            pid=29410,
            restarts=2,
            memory_bytes=96 * 1024 * 1024,
            enabled=True,
            exec_start="node /srv/web-dashboard/server.js",
            stop_delay_sec=0.5,
            start_delay_sec=0.5,
            ready_message="[INF] Server listening on :3000",
            config_text='{\n  "name": "web-dashboard",\n  "exec_mode": "cluster",\n  "instances": 2\n}\n',
        )
        self._append_seed_logs(
            web,
            [
                (now - timedelta(minutes=8), LogLevel.INFO, "[INF] Server listening on :3000"),
                (now - timedelta(minutes=1), LogLevel.WARN, "[WRN] Slow request GET /api/metrics 420ms"),
            ],
        )
        self._units[web.name] = web

    def _append_seed_logs(
        self,
        unit: _MockUnit,
        items: list[tuple[datetime, LogLevel, str]],
    ) -> None:
        for ts, lvl, msg in items:
            unit.logs.append(
                LogEntry(
                    timestamp=ts,
                    level=lvl,
                    message=msg,
                    raw=msg,
                    source="stdout",
                    pid=unit.pid,
                    invocation_id=unit.invocation_id,
                )
            )

    def _emit_log(self, unit: _MockUnit, level: LogLevel, message: str) -> None:
        entry = LogEntry(
            timestamp=datetime.now(UTC),
            level=level,
            message=message,
            raw=message,
            source="stdout",
            pid=unit.pid,
            invocation_id=unit.invocation_id,
        )
        unit.logs.append(entry)
        for q in list(self._subscribers.get(unit.name, ())):
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(entry)

    async def probe(self) -> ProbeResult:
        return ProbeResult(available=True, detail="running (mock)", version=f"mock-{self.flavor} 1.0")

    def _to_summary(self, u: _MockUnit) -> ServiceSummary:
        return ServiceSummary(
            ref=ServiceRef(controller_id=self.id, name=u.name),
            status=u.status,
            raw_status=u.raw_status,
            description=u.description,
            pid=u.pid,
            started_at=u.started_at if u.status is ServiceStatus.RUNNING else None,
            restarts=u.restarts,
            memory_bytes=u.memory_bytes if u.status is ServiceStatus.RUNNING else None,
            enabled=u.enabled,
            invocation_id=u.invocation_id,
            stop_timeout_sec=150.0 if self.flavor == "systemd" else 30.0,
            load_state="loaded",
        )

    async def list_services(self, *, include_all: bool = False) -> list[ServiceSummary]:
        return [
            self._to_summary(u)
            for u in self._units.values()
            if include_all or u.focused
        ]

    async def get_detail(self, service_name: str) -> ServiceDetail:
        u = self._units[service_name]
        summary = self._to_summary(u)
        props = [
            ("Name", u.name),
            ("Backend", self.display_name),
            ("State", u.raw_status),
            ("ExecStart", u.exec_start),
            ("TimeoutStop", "2min 30s" if self.flavor == "systemd" else "30s"),
            ("InvocationID", u.invocation_id),
        ]
        return ServiceDetail(summary=summary, properties=props, config_path=f"/mock/{u.name}")

    async def get_config(self, service_name: str) -> ConfigDocument | None:
        u = self._units[service_name]
        return ConfigDocument(
            path=f"/mock/{u.name}",
            content=u.config_text,
            syntax="json" if self.flavor == "pm2" else "ini",
            editable=False,
        )

    def get_actions(self, service: ServiceSummary | None = None) -> list[ActionDef]:
        if self.flavor == "pm2":
            actions = [
                ActionDef(
                    id="save",
                    label="PM2 Save",
                    scope=ActionScope.CONTROLLER,
                    danger=DangerLevel.SAFE,
                    description="保存当前 PM2 进程列表",
                )
            ]
        else:
            actions = [
                ActionDef(
                    id="daemon-reload",
                    label="Daemon Reload",
                    scope=ActionScope.CONTROLLER,
                    danger=DangerLevel.SAFE,
                    description="重载 systemd 用户单元",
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
                    description="重载服务配置",
                ),
            ]
        )
        if self.flavor == "pm2":
            actions.append(
                ActionDef(
                    id="flush-logs",
                    label="Flush Logs",
                    scope=ActionScope.SERVICE,
                    danger=DangerLevel.CONFIRM,
                    description="清空 PM2 日志缓冲",
                )
            )
        else:
            actions.append(
                ActionDef(
                    id="reset-failed",
                    label="Reset Failed",
                    scope=ActionScope.SERVICE,
                    danger=DangerLevel.SAFE,
                    description="清除 failed 状态",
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
            return ActionResult(ok=False, message="Mock 控制器处于只读模式", exit_code=1)

        if action_id in {"daemon-reload", "save"}:
            await asyncio.sleep(0.15 / self._action_speed)
            return ActionResult(ok=True, message=f"{action_id} 完成", duration_sec=0.15)

        if not service_name or service_name not in self._units:
            return ActionResult(ok=False, message=f"未找到服务: {service_name}", exit_code=1)

        u = self._units[service_name]

        if action_id == "stop":
            u.status = ServiceStatus.STOPPING
            u.raw_status = "deactivating (stop-sigterm)"
            self._emit_log(u, LogLevel.INFO, f"[INF] [{u.name}] 收到 SIGTERM，开始优雅退出...")
            await asyncio.sleep(u.stop_delay_sec / self._action_speed)
            u.status = ServiceStatus.STOPPED
            u.raw_status = "inactive (dead)" if self.flavor == "systemd" else "stopped"
            u.pid = None
            self._emit_log(u, LogLevel.INFO, f"[INF] [{u.name}] 服务已停止")
            return ActionResult(ok=True, message=f"{u.name} 已停止")

        if action_id == "start":
            u.status = ServiceStatus.STARTING
            u.raw_status = "activating (start)"
            u.invocation_id = secrets.token_hex(16)
            self._emit_log(u, LogLevel.INFO, f"[INF] [{u.name}] 正在启动进程...")
            await asyncio.sleep(u.start_delay_sec / self._action_speed)
            self._next_pid += 1
            u.pid = self._next_pid
            u.started_at = datetime.now(UTC)
            u.status = ServiceStatus.RUNNING
            u.raw_status = "active (running)" if self.flavor == "systemd" else "online"
            if u.ready_message:
                self._emit_log(u, LogLevel.INFO, u.ready_message)
            return ActionResult(ok=True, message=f"{u.name} 启动完成 (PID={u.pid})")

        if action_id == "restart":
            u.status = ServiceStatus.STOPPING
            u.raw_status = "deactivating (stop-sigterm)"
            self._emit_log(u, LogLevel.INFO, f"[INF] [{u.name}] 收到重启指令，等待优雅关停...")
            await asyncio.sleep(u.stop_delay_sec / self._action_speed)
            u.status = ServiceStatus.STARTING
            u.raw_status = "activating (start)"
            u.invocation_id = secrets.token_hex(16)
            self._next_pid += 1
            u.pid = self._next_pid
            self._emit_log(u, LogLevel.INFO, f"[INF] [{u.name}] 新进程已拉起 (PID={u.pid})")
            await asyncio.sleep(u.start_delay_sec / self._action_speed)
            u.started_at = datetime.now(UTC)
            u.status = ServiceStatus.RUNNING
            u.raw_status = "active (running)" if self.flavor == "systemd" else "online"
            if u.ready_message:
                self._emit_log(u, LogLevel.INFO, u.ready_message)
            return ActionResult(ok=True, message=f"{u.name} 重启完成 (PID={u.pid})")

        if action_id == "reload":
            self._emit_log(u, LogLevel.INFO, f"[INF] [{u.name}] 配置重载完成")
            return ActionResult(ok=True, message=f"{u.name} 已重载")

        if action_id == "reset-failed":
            u.restarts = 0
            if u.status is ServiceStatus.FAILED:
                u.status = ServiceStatus.STOPPED
                u.raw_status = "inactive (dead)"
            return ActionResult(ok=True, message=f"{u.name} failed 状态已清除")

        if action_id == "flush-logs":
            u.logs.clear()
            return ActionResult(ok=True, message=f"{u.name} 日志已清空")

        return ActionResult(ok=False, message=f"未知动作: {action_id}", exit_code=2)

    async def fetch_logs(self, service_name: str, query: LogQuery) -> list[LogEntry]:
        u = self._units[service_name]
        items = list(u.logs)
        if query.time_range is LogTimeRange.CURRENT_RUN and query.invocation_id:
            items = [e for e in items if e.invocation_id == query.invocation_id]
        return items[-query.lines :]

    async def stream_logs(self, service_name: str, query: LogQuery) -> AsyncIterator[LogEntry]:
        for entry in await self.fetch_logs(service_name, query):
            yield entry

        q: asyncio.Queue[LogEntry] = asyncio.Queue(maxsize=256)
        self._subscribers.setdefault(service_name, set()).add(q)
        tick = 0
        try:
            while True:
                try:
                    entry = await asyncio.wait_for(q.get(), timeout=3.5)
                    yield entry
                except TimeoutError:
                    u = self._units.get(service_name)
                    if u is not None and u.status is ServiceStatus.RUNNING:
                        tick += 1
                        msg = (
                            f"[WRN] [{u.name}] 心跳检查抖动 #{tick}"
                            if tick % 5 == 0
                            else f"[INF] [{u.name}] 周期健康心跳 #{tick} (PID={u.pid})"
                        )
                        self._emit_log(u, LogLevel.INFO, msg)
        finally:
            subs = self._subscribers.get(service_name)
            if subs is not None:
                subs.discard(q)

    async def close(self) -> None:
        self._subscribers.clear()


def create_mock_controller(cfg: ControllerConfig) -> MockController:
    """Factory entry point for MockController."""
    flavor = str(cfg.options.get("flavor", "systemd"))
    speed = float(cfg.options.get("action_speed", 1.0))
    return MockController(
        controller_id=cfg.id,
        flavor=flavor,
        display_name=cfg.display_name,
        read_only=bool(cfg.read_only) if cfg.read_only is not None else False,
        action_speed=speed,
    )
