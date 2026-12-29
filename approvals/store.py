from dataclasses import dataclass, field
from datetime import UTC, datetime


@dataclass
class ApprovalRecord:
    stage: str
    reason: str
    approved: bool
    decided_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


class ApprovalStore:
    def __init__(self) -> None:
        self.records: list[ApprovalRecord] = []

    def record(self, stage: str, reason: str, approved: bool) -> ApprovalRecord:
        rec = ApprovalRecord(stage=stage, reason=reason, approved=approved)
        self.records.append(rec)
        return rec
