import json
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path


@dataclass
class ApprovalRecord:
    stage: str
    reason: str
    approved: bool
    correlation_id: str
    approver: str
    decided_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


class ApprovalStore:
    def __init__(self, audit_path: str | Path | None = None) -> None:
        self.records: list[ApprovalRecord] = []
        self.audit_path = Path(audit_path) if audit_path else None
        self._lock = threading.Lock()

    def record(
        self,
        stage: str,
        reason: str,
        approved: bool,
        correlation_id: str,
        approver: str = "operator",
    ) -> ApprovalRecord:
        rec = ApprovalRecord(
            stage=stage,
            reason=reason,
            approved=approved,
            correlation_id=correlation_id,
            approver=approver,
        )
        with self._lock:
            if self.audit_path:
                self.audit_path.parent.mkdir(parents=True, exist_ok=True)
                with self.audit_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(rec.__dict__) + "\n")
            self.records.append(rec)
        return rec
