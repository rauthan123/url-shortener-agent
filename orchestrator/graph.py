import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

from orchestrator.gates import policy_guardrail_gate
from orchestrator.telemetry import RunTelemetry


class StageStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    PASSED = "passed"
    FAILED = "failed"
    ROLLED_BACK = "rolled_back"


@dataclass
class Stage:
    name: str
    deps: list[str]
    handler: Callable[[dict], dict]
    requires_approval: bool = False
    max_retries: int = 2


class GovernedOrchestrator:
    def __init__(
        self,
        stages: list[Stage],
        approval_fn: Callable[[str, dict], bool] | None = None,
    ) -> None:
        self.stages = {s.name: s for s in stages}
        self.approval_fn = approval_fn or (lambda name, ctx: True)
        self.lineage: list[dict] = []

    def run(self, initial_context: dict) -> dict:
        ctx = dict(initial_context)
        state = {name: StageStatus.PENDING for name in self.stages}
        telemetry = RunTelemetry()
        checkpoints: dict[str, dict] = {}

        allowed, reason = policy_guardrail_gate(ctx)
        if not allowed:
            telemetry.ended_at = time.perf_counter()
            self.lineage.append(
                {"stage": "entry_gate", "event": "blocked", "reason": reason}
            )
            return {
                "status": "blocked_by_policy",
                "reason": reason,
                "context": ctx,
                "state": {k: v.value for k, v in state.items()},
                "lineage": self.lineage,
                "telemetry": telemetry.to_dict(),
            }

        while any(
            v not in (StageStatus.PASSED, StageStatus.ROLLED_BACK)
            for v in state.values()
        ):
            ready = [
                s
                for name, s in self.stages.items()
                if state[name] == StageStatus.PENDING
                and all(state[d] == StageStatus.PASSED for d in s.deps)
            ]
            if not ready:
                break

            for stage in ready:
                checkpoints[stage.name] = dict(ctx)
                state[stage.name] = StageStatus.RUNNING

                if stage.requires_approval and not self.approval_fn(stage.name, ctx):
                    state[stage.name] = StageStatus.WAITING_APPROVAL
                    self.lineage.append(
                        {"stage": stage.name, "event": "approval_blocked"}
                    )
                    telemetry.ended_at = time.perf_counter()
                    return {
                        "status": "halted_for_approval",
                        "context": ctx,
                        "state": {k: v.value for k, v in state.items()},
                        "lineage": self.lineage,
                        "telemetry": telemetry.to_dict(),
                    }

                attempt = 0
                while True:
                    try:
                        updates = stage.handler(ctx)
                        ctx.update(updates or {})
                        ok, gate_reason = policy_guardrail_gate(ctx)
                        if not ok:
                            raise RuntimeError(gate_reason)
                        state[stage.name] = StageStatus.PASSED
                        self.lineage.append(
                            {
                                "stage": stage.name,
                                "event": "passed",
                                "attempt": attempt + 1,
                            }
                        )
                        break
                    except RuntimeError as exc:
                        attempt += 1
                        telemetry.retries += 1
                        self.lineage.append(
                            {
                                "stage": stage.name,
                                "event": "retry",
                                "attempt": attempt,
                                "error": str(exc),
                            }
                        )
                        if attempt > stage.max_retries:
                            state[stage.name] = StageStatus.FAILED
                            ctx = checkpoints.get(stage.name, ctx)
                            state[stage.name] = StageStatus.ROLLED_BACK
                            telemetry.rollbacks += 1
                            self.lineage.append(
                                {"stage": stage.name, "event": "rolled_back"}
                            )
                            telemetry.ended_at = time.perf_counter()
                            return {
                                "status": "rolled_back",
                                "context": ctx,
                                "state": {k: v.value for k, v in state.items()},
                                "lineage": self.lineage,
                                "telemetry": telemetry.to_dict(),
                            }

        telemetry.ended_at = time.perf_counter()
        return {
            "status": "completed",
            "context": ctx,
            "state": {k: v.value for k, v in state.items()},
            "lineage": self.lineage,
            "telemetry": telemetry.to_dict(),
        }
