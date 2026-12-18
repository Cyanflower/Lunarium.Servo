"""Keyboard shortcuts help modal."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static

_HELP_TEXT = """\
[b]导航与布局[/b]
  j / k 或 ↑ / ↓    上下移动服务 / 滚动内容
  Tab / Shift+Tab   在服务列表、搜索栏、内容区切换焦点
  1 / 2 / 3         切换右侧标签：Logs / Overview / Config
  z                 切换日志全屏 Zen Mode
  a                 切换「★ 关注服务」与「◎ 全部服务」
  c                 循环切换控制器（All / systemd / ...）

[b]服务控制[/b]
  r                 Restart（后台异步执行 + 实时日志观测）
  s                 Start
  x                 Stop
  R                 Reload
  Ctrl+P            全局命令面板（daemon-reload / reset-failed / enable / 审计日志 / 主题等）

[b]日志过滤与导出[/b]
  /                 聚焦日志搜索框
  Space             暂停 / 恢复自动滚屏
  f                 开启 / 关闭 Follow 实时流
  i                 切换时间范围（本次启动 / 15m / 1h / 6h / 今天 / 全部）
  l                 切换日志级别筛选（ALL / INF+ / WRN+ / ERR+）
  y                 通过 OSC 52 复制当前过滤后的日志到本机剪贴板
  E                 导出当前过滤后的日志到 /tmp/servo-*.log

[b]安全护栏与杂项[/b]
  🔒 STRICT         核心服务受强保护，停/重启需手打服务名确认
  A                 打开本地操作审计记录
  ? / Esc / q       关闭弹窗 / 退出（自动清理全部后台日志进程）
"""


class HelpModal(ModalScreen[None]):
    """Displays keyboard shortcuts and operational guardrails."""

    BINDINGS = [
        Binding("escape", "close", "关闭", show=False),
        Binding("q", "close", "关闭", show=False),
        Binding("question_mark", "close", "关闭", show=False),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(id="help-dialog"):
            yield Static("Lunarium.Servo 快捷键与说明", id="help-title")
            with VerticalScroll(id="help-body"):
                yield Static(_HELP_TEXT)

    def action_close(self) -> None:
        self.dismiss(None)
