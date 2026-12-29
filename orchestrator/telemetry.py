import time
from dataclasses import dataclass, field


@dataclass
class RunTelemetry:
    retries: int = 0
    rollbacks: int = 0
    prior_elapsed_ms: float = 0.0
    prior_retries: int = 0
    prior_rollbacks: int = 0
    mttr_samples_ms: list[float] = field(default_factory=list)
    started_at: float = field(default_factory=time.perf_counter)
    ended_at: float | None = None

    @property
    def e2e_latency_ms(self) -> float:
        end = self.ended_at if self.ended_at is not None else time.perf_counter()
        return round(self.prior_elapsed_ms + (end - self.started_at) * 1000, 2)

    def to_dict(self) -> dict:
        return {
            "retries": self.retries,
            "rollbacks": self.rollbacks,
            "e2e_latency_ms": self.e2e_latency_ms,
            "mttr_samples_ms": self.mttr_samples_ms,
        }
