"""Overview panel displaying structured KV metadata and all capability-driven actions."""

from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import DataTable

from servo.core import SafetyDecision
from servo.models import ActionDef, DangerLevel, ServiceDetail, ServiceRef
from servo.ui.widgets.chip import ActionChip


class OverviewPane(Vertical):
    """Generic detail view driven purely by ServiceDetail.properties and ActionDef."""

    class ActionRequested(Message):
        def __init__(self, ref: ServiceRef, action_id: str) -> None:
            super().__init__()
            self.ref = ref
            self.action_id = action_id

    def __init__(self) -> None:
        super().__init__(id="view-overview")
        self._ref: ServiceRef | None = None

    def compose(self) -> ComposeResult:
        yield Horizontal(id="overview-actions")
        yield DataTable(id="overview-table", cursor_type="row", zebra_stripes=False)

    def on_mount(self) -> None:
        table = self.query_one("#overview-table", DataTable)
        table.add_column("属性", key="prop", width=18)
        table.add_column("值", key="value")

    async def update_detail(
        self,
        detail: ServiceDetail | None,
        actions: list[tuple[ActionDef, SafetyDecision]],
    ) -> None:
        self._ref = detail.summary.ref if detail is not None else None
        actions_bar = self.query_one("#overview-actions", Horizontal)
        await actions_bar.remove_children()

        for action, decision in actions:
            cls = ""
            if decision.danger is DangerLevel.STRICT:
                cls = "-danger"
            elif decision.danger is DangerLevel.CONFIRM:
                cls = "-warn"
            label = Text()
            if action.shortcut:
                label.append(f"[{action.shortcut}] ", style="#87afff" if decision.allowed else "#444444")
            label.append(action.label)
            chip = ActionChip(
                label,
                f"act:{action.id}",
                is_disabled=not decision.allowed,
                classes=cls,
            )
            chip.tooltip = decision.reason if not decision.allowed else action.description
            await actions_bar.mount(chip)

        table = self.query_one("#overview-table", DataTable)
        table.clear(columns=False)
        if detail is None:
            table.add_row(Text("状态", style="#767676"), "未选择服务")
            return

        for key, value in detail.properties:
            table.add_row(Text(key, style="#767676"), Text(value, style="#d0d0d0"))

    def on_action_chip_pressed(self, event: ActionChip.Pressed) -> None:
        if self._ref is not None and event.chip_id.startswith("act:"):
            self.post_message(self.ActionRequested(self._ref, event.chip_id[4:]))
