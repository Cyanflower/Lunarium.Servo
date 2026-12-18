"""Local audit log viewer modal."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import DataTable, Static

from servo.core import AuditRecord


class AuditModal(ModalScreen[None]):
    """Shows recent control actions logged to audit.jsonl."""

    BINDINGS = [
        Binding("escape", "close", "关闭", show=False),
        Binding("q", "close", "关闭", show=False),
    ]

    def __init__(self, records: list[AuditRecord], audit_path: str) -> None:
        super().__init__()
        self._records = records
        self._audit_path = audit_path

    def compose(self) -> ComposeResult:
        with Vertical(id="audit-dialog"):
            yield Static(f"最近操作审计记录 ({self._audit_path})", id="audit-title")
            yield DataTable(id="audit-table", cursor_type="row", zebra_stripes=True)

    def on_mount(self) -> None:
        table = self.query_one("#audit-table", DataTable)
        table.add_column("时间 (UTC)", width=20)
        table.add_column("结果", width=6)
        table.add_column("控制器", width=16)
        table.add_column("目标", width=26)
        table.add_column("动作", width=14)
        table.add_column("耗时", width=8)
        table.add_column("信息")

        for rec in self._records:
            table.add_row(
                rec.timestamp[:19].replace("T", " "),
                "OK" if rec.ok else "FAIL",
                rec.controller_id,
                rec.service or "(controller)",
                rec.action_id,
                f"{rec.duration_sec:.1f}s",
                rec.message,
            )

    def action_close(self) -> None:
        self.dismiss(None)
