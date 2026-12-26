# Lunarium.Servo (`servo`)

面向远端 Linux 生产服务器的**通用交互式服务控制 TUI**（Python + Textual / TCSS）。

- **控制器模块化拓展**：通过 `ServiceController` 协议与 `ControllerRegistry`（含 `servo.controllers` entry points）解耦后端与 UI；内置 `systemd`（`--user` 与 `--system`）、`pm2`（fork & cluster 聚合、零停机 `reload`、`flush-logs`、`reset-restarts`、`save` / `resurrect`、安全脱敏配置快照、支持轮转与截断恢复的日志文件实时 tailing）、`docker` / `podman`（容器发现、healthcheck 与 OOM 状态、缓存 CPU/内存统计、脱敏 inspect 快照、基于 `StartedAt` 的本次运行日志过滤、stdout/stderr 双路并发实时流、`start/stop/restart/pause/unpause/kill`）与 `mock`，未来接入 `supervisor` 等无需改动 UI 层。
- **双层日志过滤与解析**：`journalctl -o json` 底层时间范围 / 本次启动 (`_SYSTEMD_INVOCATION_ID`) + 前端环形缓冲零延迟关键字/正则/排除/级别过滤 + 可插拔 `LogParser`（支持从 ANSI 彩色 stdout 日志提取 `[INF]/[WRN]/[ERR]`）。
- **生产友好护栏**：不隐式调用 `sudo`；三级确认（`safe` / `confirm` / `strict` 手打服务名）；动态适配长优雅停机超时（`TimeoutStopUSec + 30s`）；崩溃循环告警；本地 JSONL 操作审计。
- **响应式双栏布局**：宽屏左右双栏常驻、窄屏自动切上下栏、极窄屏压缩表格列、`z` 键一键全屏日志（Zen Mode），样式由独立 `.tcss` 控制并支持外部覆写。

## 快速开始

### 本地开发与演示

```bash
uv sync --group dev
uv run servo --mock           # 启动双控制器演示（systemd + pm2 mock）
uv run servo --mock --check   # 非交互检查配置与服务发现
uv run pytest
uv run ruff check src tests
```

### 部署到远端生产 VPS（无需 `sudo`，兼容 Debian 13 PEP 668）

```bash
# 1. 本地打包纯 Python wheel
uv build

# 2. 上传 wheel 到目标 VPS 后，装入用户独立 venv 并软链到 ~/.local/bin/servo
python3 -m venv ~/.local/share/lunarium-servo/venv
~/.local/share/lunarium-servo/venv/bin/pip install --upgrade ./lunarium_servo-*.whl
mkdir -p ~/.local/bin
ln -sf ~/.local/share/lunarium-servo/venv/bin/servo ~/.local/bin/servo

# 3. （可选）放置配置文件
mkdir -p ~/.config/lunarium-servo
cp examples/config.lunarium.toml ~/.config/lunarium-servo/config.toml

# 4. 验证环境并启动
servo --check
servo
```

> 零配置下直接运行 `servo` 也会自动探测 `systemctl --user` 并展示全部用户级服务。

## 常用快捷键

| 按键 | 功能 |
|---|---|
| `j` / `k` 或 `↑` / `↓` | 切换服务 / 滚动 |
| `1` / `2` / `3` | 切换右侧面板：`Logs` / `Overview` / `Config` |
| `z` / `a` / `c` | 全屏日志（Zen）/ 切「关注·全部」/ 切控制器 |
| `r` / `s` / `x` / `R` | Restart / Start / Stop / Reload |
| `Ctrl+P` | 全局命令面板（含 `daemon-reload`、`reset-failed`、`enable/disable` 等） |
| `/` / `Space` / `f` / `i` / `l` | 搜索日志 / 暂停滚屏 / Follow / 时间范围 / 级别过滤 |
| `y` / `E` / `A` / `?` | OSC 52 复制日志 / 导出日志 / 审计记录 / 帮助 |

## 扩展新控制器（如 Supervisor）

1. 实现 [`ServiceController`](src/servo/interfaces/controller.py) 协议并声明 `ControllerCapability`。
2. 在外部包的 `pyproject.toml` 注册 `[project.entry-points."servo.controllers"]`，或直接注册到 `ControllerRegistry`。
3. 在 `config.toml` 添加一段 `[[controllers]]` 即可在顶栏与命令面板中自动生效。
