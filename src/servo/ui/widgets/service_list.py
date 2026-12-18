"""Rounded service list card with instant search, left active bar, and flicker-free refresh."""

from __future__ import annotations

import contextlib

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import DataTable, Input

from servo.core import ManagedService, ProtectionLevel
from servo.models import ServiceRef
from servo.ui.formatters import format_bytes, format_status_icon


class ServiceListPane(Vertical):
    """Displays discovered services inside a clean rounded card."""

    class ServiceSelected(Message):
        def __init__(self, ref: ServiceRef) -> None:
            super().__init__()
            self.ref = ref

    def __init__(self) -> None:
        super().__init__(id="service-pane")
        self._all_services: list[ManagedService] = []
        self._visible_refs: list[ServiceRef] = []
        self._selected_ref: ServiceRef | None = None
        self._search_text: str = ""
        self._compact_mode: bool = False

    def compose(self) -> ComposeResult:
        with Horizontal(id="service-filter-row"):
            yield Input(placeholder="/ 筛选服务…", id="service-search-input")
        yield DataTable(
            id="service-table",
            cursor_type="row",
            show_header=False,
            zebra_stripes=False,
        )

    def on_mount(self) -> None:
        self.border_title = "Services"
        self.border_subtitle = "0 services"
        self._configure_columns()

    def _configure_columns(self) -> None:
        table = self.query_one("#service-table", DataTable)
        with table.prevent(DataTable.RowHighlighted):
            table.clear(columns=True)
            self._visible_refs = []
            if self._compact_mode:
                table.add_column("", key="icon", width=2)
                table.add_column("", key="name")
                table.add_column("", key="state", width=12)
            else:
                table.add_column("", key="icon", width=2)
                table.add_column("", key="name")
                table.add_column("", key="mem", width=7)
                table.add_column("", key="restarts", width=2)

    def set_compact_mode(self, compact: bool) -> None:
        if compact != self._compact_mode:
            self._compact_mode = compact
            self._configure_columns()
            self._render_rows()

    def set_services(self, services: list[ManagedService]) -> None:
        self._all_services = services
        self._render_rows()

    def focus_search(self) -> None:
        self.query_one("#service-search-input", Input).focus()

    def focus_table(self) -> None:
        self.query_one("#service-table", DataTable).focus()

    @property
    def selected_ref(self) -> ServiceRef | None:
        return self._selected_ref

    def move_cursor(self, delta: int) -> None:
        table = self.query_one("#service-table", DataTable)
        if not self._visible_refs:
            return
        new_row = max(0, min(len(self._visible_refs) - 1, table.cursor_row + delta))
        table.move_cursor(row=new_row)

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "service-search-input":
            self._search_text = event.value.strip().lower()
            self._render_rows()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "service-search-input":
            self.focus_table()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        row_key = event.row_key.value if event.row_key is not None else None
        if not row_key:
            return
        try:
            ref = ServiceRef.parse(str(row_key))
        except ValueError:
            return
        if ref != self._selected_ref:
            old_ref = self._selected_ref
            self._selected_ref = ref
            self._update_active_marker(old_ref, ref)
            self.post_message(self.ServiceSelected(ref))

    def _filtered_services(self) -> list[ManagedService]:
        if not self._search_text:
            return self._all_services
        q = self._search_text
        return [
            item
            for item in self._all_services
            if q in item.display_name.lower()
            or q in item.ref.name.lower()
            or q in item.group.lower()
            or q in item.summary.raw_status.lower()
        ]

    def _build_icon_cell(self, item: ManagedService, *, selected: bool) -> Text:
        cell = Text()
        cell.append("▎" if selected else " ", style="#87afff" if selected else "")
        cell.append_text(
            format_status_icon(
                item.summary.status,
                crash_loop=item.crash_loop.is_crash_loop,
            )
        )
        return cell

    def _build_name_cell(self, item: ManagedService, *, selected: bool) -> Text:
        label = Text()
        label.append(item.display_name, style="#eeeeee" if selected else "#d0d0d0")
        if item.protection is ProtectionLevel.STRICT:
            label.append(" 🔒", style="#ffd787")
        elif item.protection is ProtectionLevel.READONLY:
            label.append(" RO", style="#767676")
        if item.active_task is not None and item.active_task.is_running:
            label.append(" ⏳", style="bold #ffd787")
        return label

    def _build_row_cells(self, item: ManagedService, *, selected: bool) -> tuple[Text, ...]:
        icon_cell = self._build_icon_cell(item, selected=selected)
        label = self._build_name_cell(item, selected=selected)
        if self._compact_mode:
            return (icon_cell, label, Text(item.summary.raw_status[:12], style="#767676"))
        mem = Text(format_bytes(item.summary.memory_bytes), style="#767676")
        restarts_val = item.summary.restarts
        restarts_text = Text(
            "-" if restarts_val is None else str(restarts_val),
            style="bold #ff5f87"
            if item.crash_loop.is_crash_loop
            else ("#ffd787" if (restarts_val or 0) > 0 else "#585858"),
        )
        return (icon_cell, label, mem, restarts_text)

    def _update_active_marker(self, old_ref: ServiceRef | None, new_ref: ServiceRef | None) -> None:
        table = self.query_one("#service-table", DataTable)
        by_ref = {item.ref: item for item in self._all_services}
        for ref, is_sel in ((old_ref, False), (new_ref, True)):
            if ref is None or ref not in by_ref:
                continue
            item = by_ref[ref]
            with contextlib.suppress(Exception):
                table.update_cell(ref.key, "icon", self._build_icon_cell(item, selected=is_sel))
                table.update_cell(ref.key, "name", self._build_name_cell(item, selected=is_sel))

    def _render_rows(self) -> None:
        table = self.query_one("#service-table", DataTable)
        filtered = self._filtered_services()
        prev_ref = self._selected_ref
        new_refs = [item.ref for item in filtered]

        self.border_subtitle = (
            f"{len(filtered)}/{len(self._all_services)}"
            if self._search_text
            else f"{len(filtered)} services"
        )

        # Fast path: identical visible service order -> update cells in-place without clearing table
        if new_refs == self._visible_refs and table.row_count == len(new_refs):
            col_keys = ("icon", "name", "state") if self._compact_mode else ("icon", "name", "mem", "restarts")
            for item in filtered:
                is_sel = item.ref == prev_ref
                cells = self._build_row_cells(item, selected=is_sel)
                for col_key, cell_val in zip(col_keys, cells, strict=True):
                    with contextlib.suppress(Exception):
                        table.update_cell(item.ref.key, col_key, cell_val)
            return

        # Rebuild path: visible rows changed -> suppress RowHighlighted at source so row 0 never flashes
        target_row_index: int | None = None
        for idx, ref in enumerate(new_refs):
            if prev_ref == ref:
                target_row_index = idx
                break

        chosen_idx = target_row_index if target_row_index is not None else (0 if new_refs else None)
        chosen_ref = new_refs[chosen_idx] if chosen_idx is not None else None

        with table.prevent(DataTable.RowHighlighted):
            table.clear(columns=False)
            self._visible_refs = new_refs
            for item in filtered:
                cells = self._build_row_cells(item, selected=(item.ref == chosen_ref))
                table.add_row(*cells, key=item.ref.key)
            if chosen_idx is not None:
                table.move_cursor(row=chosen_idx)

        if chosen_ref != prev_ref:
            self._selected_ref = chosen_ref
            if chosen_ref is not None:
                self.post_message(self.ServiceSelected(chosen_ref))
