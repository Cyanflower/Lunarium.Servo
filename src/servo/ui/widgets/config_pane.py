"""Read-only syntax-highlighted service configuration viewer with transparent background."""

from __future__ import annotations

from rich.syntax import Syntax
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.widgets import Static

from servo.models import ConfigDocument
from servo.ui.widgets.chip import ActionChip


class ConfigPane(Vertical):
    """Renders ConfigDocument with transparent-background syntax highlighting."""

    class EditRequested(Message):
        def __init__(self, doc: ConfigDocument) -> None:
            super().__init__()
            self.doc = doc

    def __init__(self, *, allow_edit: bool = False) -> None:
        super().__init__(id="view-config")
        self._allow_edit = allow_edit
        self._doc: ConfigDocument | None = None

    def compose(self) -> ComposeResult:
        with Horizontal(id="config-toolbar"):
            yield Static("未加载配置文件", id="config-path-label")
            yield Static("", classes="ctrl-spacer")
            yield ActionChip(
                "编辑 ($EDITOR)",
                "edit:config",
                is_disabled=True,
                id="chip-edit-config",
            )
        with VerticalScroll(id="config-scroll"):
            yield Static("", id="config-content")

    def update_document(self, doc: ConfigDocument | None) -> None:
        self._doc = doc
        path_lbl = self.query_one("#config-path-label", Static)
        content_view = self.query_one("#config-content", Static)
        edit_chip = self.query_one("#chip-edit-config", ActionChip)

        if doc is None:
            path_lbl.update("该控制器未提供配置文件预览")
            content_view.update("")
            edit_chip.set_disabled(True)
            return

        path_lbl.update(doc.path)
        can_edit = self._allow_edit and doc.editable
        edit_chip.set_disabled(not can_edit)
        edit_chip.tooltip = (
            "打开外部编辑器编辑配置"
            if can_edit
            else "生产默认只读（可在 config.toml 中设置 ui.allow_edit_config = true）"
        )
        syntax = Syntax(
            doc.content,
            doc.syntax,
            theme="ansi_dark",
            background_color="default",
            line_numbers=True,
            word_wrap=False,
        )
        content_view.update(syntax)

    def on_action_chip_pressed(self, event: ActionChip.Pressed) -> None:
        if event.chip_id == "edit:config" and self._doc is not None:
            self.post_message(self.EditRequested(self._doc))
