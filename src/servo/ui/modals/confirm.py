"""Confirmation modal supporting both normal (y/Enter) and strict (typed-token) guardrails."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Static

from servo.models import DangerLevel


class ConfirmActionModal(ModalScreen[bool]):
    """Blocks mutating actions until explicitly confirmed by the operator."""

    BINDINGS = [
        Binding("escape", "cancel", "取消", show=False),
        Binding("n", "cancel", "取消", show=False),
    ]

    def __init__(
        self,
        *,
        title: str,
        body: str,
        danger: DangerLevel,
        confirm_token: str = "",
    ) -> None:
        super().__init__()
        self._title = title
        self._body = body
        self._danger = danger
        self._confirm_token = confirm_token

    def compose(self) -> ComposeResult:
        strict_cls = "-strict" if self._danger is DangerLevel.STRICT else ""
        with Vertical(id="confirm-dialog", classes=strict_cls):
            yield Static(self._title, id="confirm-title")
            yield Static(self._body, id="confirm-body")
            if self._danger is DangerLevel.STRICT:
                yield Input(
                    placeholder=f"请输入 {self._confirm_token} 以解锁确认…",
                    id="confirm-token-input",
                )
            with Horizontal(id="confirm-buttons"):
                yield Button("取消 (Esc)", id="btn-cancel", variant="default")
                yield Button(
                    "确认执行",
                    id="btn-confirm",
                    variant="error" if self._danger is DangerLevel.STRICT else "warning",
                    disabled=self._danger is DangerLevel.STRICT,
                )

    def on_mount(self) -> None:
        if self._danger is DangerLevel.STRICT:
            self.query_one("#confirm-token-input", Input).focus()
        else:
            self.query_one("#btn-confirm", Button).focus()

    def on_key(self, event) -> None:
        if self._danger is not DangerLevel.STRICT and event.key == "y":
            self.dismiss(True)

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "confirm-token-input":
            matched = event.value.strip() == self._confirm_token
            self.query_one("#btn-confirm", Button).disabled = not matched

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if (
            event.input.id == "confirm-token-input"
            and event.value.strip() == self._confirm_token
        ):
            self.dismiss(True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn-confirm":
            self.dismiss(True)
        else:
            self.dismiss(False)

    def action_cancel(self) -> None:
        self.dismiss(False)
