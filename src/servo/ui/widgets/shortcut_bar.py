"""Minimal 1-line transparent bottom shortcut bar replacing Textual's heavy Footer."""

from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.message import Message
from textual.widgets import Static


class _HintItem(Static):
    class Clicked(Message):
        def __init__(self, action_name: str) -> None:
            super().__init__()
            self.action_name = action_name

    def __init__(self, key: str, label: str, action_name: str) -> None:
        text = Text()
        text.append(key, style="bold #87afff")
        text.append(f" {label}", style="#767676")
        super().__init__(text, classes="hint-item")
        self._action_name = action_name

    def on_click(self) -> None:
        if self._action_name:
            self.post_message(self.Clicked(self._action_name))


class ShortcutBar(Horizontal):
    """Low-profile single-line keybinding strip for modern SSH TUI ergonomics."""

    class ShortcutClicked(Message):
        def __init__(self, action_name: str) -> None:
            super().__init__()
            self.action_name = action_name

    def __init__(self) -> None:
        super().__init__(id="shortcut-bar")

    def compose(self) -> ComposeResult:
        yield _HintItem("↑↓", "切换", "")
        yield _HintItem("r", "重启", "restart_service")
        yield _HintItem("x", "停止", "stop_service")
        yield _HintItem("/", "搜索", "focus_search")
        yield _HintItem("Space", "暂停", "toggle_pause")
        yield _HintItem("z", "全屏", "toggle_zen")
        yield _HintItem("y", "复制", "copy_logs")
        yield Static("", classes="ctrl-spacer")
        yield _HintItem("^P", "命令面板", "command_palette")
        yield _HintItem("?", "全部", "show_help")
        yield _HintItem("q", "退出", "quit")

    def on__hint_item_clicked(self, event: _HintItem.Clicked) -> None:
        self.post_message(self.ShortcutClicked(event.action_name))
