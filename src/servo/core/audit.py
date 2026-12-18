"""Local JSONL audit logger for service control actions."""

from __future__ import annotations

import getpass
import json
import socket
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from servo.models import ActionResult


@dataclass(slots=True)
class AuditRecord:
    """Single immutable audit event written after an action completes."""

    timestamp: str
    user: str
    host: str
    controller_id: str
    service: str | None
    action_id: str
    ok: bool
    exit_code: int
    duration_sec: float
    message: str


class AuditLogger:
    """Appends action outcomes to a local JSONL file without ever crashing the TUI."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._user = self._safe_user()
        self._host = socket.gethostname()

    @staticmethod
    def _safe_user() -> str:
        try:
            return getpass.getuser()
        except Exception:
            return "unknown"

    def record(
        self,
        *,
        controller_id: str,
        service: str | None,
        action_id: str,
        result: ActionResult,
    ) -> AuditRecord:
        entry = AuditRecord(
            timestamp=datetime.now(UTC).isoformat(),
            user=self._user,
            host=self._host,
            controller_id=controller_id,
            service=service,
            action_id=action_id,
            ok=result.ok,
            exit_code=result.exit_code,
            duration_sec=round(result.duration_sec, 3),
            message=result.message,
        )
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(asdict(entry), ensure_ascii=False) + "\n")
        except OSError:
            pass
        return entry

    def read_recent(self, limit: int = 50) -> list[AuditRecord]:
        if not self.path.exists():
            return []
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []

        records: list[AuditRecord] = []
        for line in lines[-limit:]:
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
                records.append(AuditRecord(**raw))
            except Exception:
                continue
        records.reverse()
        return records
