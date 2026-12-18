"""Top controller filter bar and host health summary."""

from __future__ import annotations

import socket

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.message import Message
from textual.widgets import Static

from servo.interfaces import ProbeResult, ServiceController


class _ClickableLabel(Static):
    """Lightweight clickable top-bar item."""

    class Clicked(Message):
        def __init__(self, target_id: str) -> None:
            super().__init__()
            self.target_id = target_id

    def __init__(self, label: str, target_id: str, **kwargs) -> None:
        super().__init__(label, **kwargs)
        self._target_id = target_id

    def on_click(self) -> None:
        self.post_message(self.Clicked(self._target_id))


class ControllerBar(Horizontal):
    """Displays brand, active controller filter tabs, focus toggle, and live counts."""

    class ControllerSelected(Message):
        def __init__(self, controller_id: str | None) -> None:
            super().__init__()
            self.controller_id = controller_id

    class FocusToggled(Message):
        pass

    def __init__(
        self,
        controllers: list[ServiceController],
        probe_results: dict[str, ProbeResult],
        *,
        active_controller: str | None = None,
        focus_only: bool = True,
    ) -> None:
        super().__init__(id="controller-bar")
        self._controllers = controllers
        self._probe_results = probe_results
        self._active_controller = active_controller
        self._focus_only = focus_only
        self._host = socket.gethostname()

    def compose(self) -> ComposeResult:
        yield Static("◈ SERVO", classes="ctrl-brand")
        all_cls = "ctrl-tab -active" if self._active_controller is None else "ctrl-tab"
        yield _ClickableLabel("All", "ctrl:__all__", classes=all_cls, id="ctrl-tab-all")

        for ctrl in self._controllers:
            probe = self._probe_results.get(ctrl.id)
            available = probe.available if probe is not None else True
            cls_parts = ["ctrl-tab"]
            if self._active_controller == ctrl.id:
                cls_parts.append("-active")
            if not available:
                cls_parts.append("-unavailable")
            suffix = " RO" if ctrl.read_only else ""
            if not available:
                suffix += " ✖"
            yield _ClickableLabel(
                f"{ctrl.display_name}{suffix}",
                f"ctrl:{ctrl.id}",
                classes=" ".join(cls_parts),
                id=f"ctrl-tab-{ctrl.id}",
            )

        focus_label = "★ 关注" if self._focus_only else "◎ 全部"
        yield _ClickableLabel(
            focus_label,
            "toggle:focus",
            classes="ctrl-focus-pill",
            id="ctrl-focus-pill",
        )
        yield Static("", classes="ctrl-spacer")
        yield Static("", classes="ctrl-summary", id="ctrl-summary")

    def on__clickable_label_clicked(self, event: _ClickableLabel.Clicked) -> None:
        if event.target_id == "toggle:focus":
            self.post_message(self.FocusToggled())
        elif event.target_id == "ctrl:__all__":
            self.post_message(self.ControllerSelected(None))
        elif event.target_id.startswith("ctrl:"):
            self.post_message(self.ControllerSelected(event.target_id[5:]))

    def update_state(
        self,
        *,
        active_controller: str | None,
        focus_only: bool,
        running: int,
        failed: int,
        total: int,
    ) -> None:
        self._active_controller = active_controller
        self._focus_only = focus_only

        all_tab = self.query_one("#ctrl-tab-all", _ClickableLabel)
        all_tab.set_class(active_controller is None, "-active")
        for ctrl in self._controllers:
            tab = self.query_one(f"#ctrl-tab-{ctrl.id}", _ClickableLabel)
            tab.set_class(active_controller == ctrl.id, "-active")

        focus_pill = self.query_one("#ctrl-focus-pill", _ClickableLabel)
        focus_pill.update("★ 关注" if focus_only else "◎ 全部")

        summary = Text()
        summary.append("● ", style="#5fd7af")
        summary.append(f"{running}/{total} 运行", style="#9e9e9e")
        if failed > 0:
            summary.append(f"  ✖ {failed} 异常", style="bold #ff5f87")
        summary.append(f"  ·  {self._host}", style="#767676")
        self.query_one("#ctrl-summary", Static).update(summary)

    def update_probes(self, probe_results: dict[str, ProbeResult]) -> None:
        self._probe_results = dict(probe_results)
        for ctrl in self._controllers:
            probe = self._probe_results.get(ctrl.id)
            available = probe.available if probe is not None else True
            tab = self.query_one(f"#ctrl-tab-{ctrl.id}", _ClickableLabel)
            tab.set_class(not available, "-unavailable")
            suffix = " RO" if ctrl.read_only else ""
            if not available:
                suffix += " ✖"
            tab.update(f"{ctrl.display_name}{suffix}")
