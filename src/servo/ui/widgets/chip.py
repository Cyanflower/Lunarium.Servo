"""Lightweight flat clickable chip widget (replaces bulky bordered buttons)."""

from __future__ import annotations

from rich.text import Text
from textual.message import Message
from textual.widgets import Static


class ActionChip(Static):
    """Minimal inline clickable chip with hover and disabled styling."""

    class Pressed(Message):
        def __init__(self, chip: ActionChip, chip_id: str) -> None:
            super().__init__()
            self.chip = chip
            self.chip_id = chip_id

    def __init__(
        self,
        label: str | Text,
        chip_id: str,
        *,
        is_disabled: bool = False,
        classes: str = "",
        id: str | None = None,
    ) -> None:
        cls = f"chip {classes}".strip()
        if is_disabled:
            cls = f"{cls} -disabled"
        super().__init__(label, classes=cls, id=id)
        self.chip_id = chip_id
        self._is_disabled = is_disabled

    @property
    def is_disabled(self) -> bool:
        return self._is_disabled

    def set_disabled(self, disabled: bool) -> None:
        self._is_disabled = disabled
        self.set_class(disabled, "-disabled")

    def on_click(self) -> None:
        if not self._is_disabled:
            self.post_message(self.Pressed(self, self.chip_id))
