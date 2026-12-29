import json
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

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
    entry_gate: Callable[[dict], tuple[bool, str]] | None = None
    exit_gate: Callable[[dict], tuple[bool, str]] | None = None
    fallback_handler: Callable[[dict, Exception], dict] | None = None
    rollback_handler: Callable[[dict], dict] | None = None


class GovernedOrchestrator:
    def __init__(
        self,
        stages: list[Stage],
        approval_fn: Callable[[str, dict], bool] | None = None,
        audit_dir: str | Path = "artifacts/audit",
        checkpoint_path: str | Path | None = None,
        final_exit_gate: Callable[[dict], tuple[bool, str]] | None = None,
        replan_fn: Callable[[dict, list[Stage]], list[Stage]] | None = None,
        stop_after_stage: str | None = None,
    ) -> None:
        if not stages:
            raise ValueError("At least one stage is required")
        self.stages = {s.name: s for s in stages}
        if len(self.stages) != len(stages):
            raise ValueError("Stage names must be unique")
        self.approval_fn = approval_fn or (lambda name, ctx: False)
        self.lineage: list[dict] = []
        self.audit_dir = Path(audit_dir)
        self.checkpoint_path = Path(checkpoint_path) if checkpoint_path else None
        self.final_exit_gate = final_exit_gate
        self.replan_fn = replan_fn
        self.stop_after_stage = stop_after_stage
        self._stop_event = threading.Event()
        self._lineage_persisted_count = 0
        self._validate_dag()

    def stop(self) -> None:
        self._stop_event.set()

    def resume(
        self,
        checkpoint_path: str | Path | None = None,
        context_updates: dict | None = None,
        rerun_stages: list[str] | None = None,
    ) -> dict:
        path = Path(checkpoint_path or self.checkpoint_path)
        if not path or not path.exists():
            raise FileNotFoundError("No checkpoint state exists to resume")
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("status") == "completed":
            return payload
        context = dict(payload["context"])
        context.update(context_updates or {})
        state = dict(payload["state"])
        for name in rerun_stages or []:
            if name not in state:
                raise ValueError(f"Cannot resume unknown stage '{name}'")
            state[name] = StageStatus.PENDING.value
        if payload.get("status") == "awaiting_clarification" and not rerun_stages:
            return payload
        if payload.get("status") == "awaiting_implementation" and not context_updates:
            return payload
        if self.replan_fn and any(name not in self.stages for name in state):
            self.stages = {
                stage.name
                : stage
                for stage in self.replan_fn(context, list(self.stages.values()))
            }
            self._validate_dag()
        return self.run(
            context,
            resume_state=state,
            resume_lineage=payload.get("lineage", []),
            correlation_id=payload.get("correlation_id"),
            prior_elapsed_ms=payload.get("elapsed_ms", 0.0),
            prior_retries=payload.get("telemetry", {}).get("retries", 0),
            prior_rollbacks=payload.get("telemetry", {}).get("rollbacks", 0),
            prior_mttr_samples_ms=payload.get("telemetry", {}).get(
                "mttr_samples_ms", []
            ),
        )

    def _validate_dag(self) -> None:
        for stage in self.stages.values():
            unknown = [dep for dep in stage.deps if dep not in self.stages]
            if unknown:
                raise ValueError(
                    f"Stage '{stage.name}' references unknown dependency/dependencies: {', '.join(unknown)}"
                )

        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(name: str) -> None:
            if name in visiting:
                raise ValueError(f"DAG cycle detected at stage '{name}'")
            if name in visited:
                return
            visiting.add(name)
            for dep in self.stages[name].deps:
                visit(dep)
            visiting.remove(name)
            visited.add(name)

        for name in self.stages:
            visit(name)

    def _append_lineage(self, event: dict) -> None:
        event.setdefault("timestamp", time.time())
        self.lineage.append(event)

    def _write_audit_and_checkpoint(
        self,
        correlation_id: str,
        ctx: dict,
        state: dict,
        status: str,
        telemetry: RunTelemetry,
    ) -> None:
        self.audit_dir.mkdir(parents=True, exist_ok=True)
        audit_path = self.audit_dir / f"{correlation_id}.jsonl"
        with audit_path.open("a", encoding="utf-8") as handle:
            for event in self.lineage[self._lineage_persisted_count :]:
                handle.write(json.dumps(event, default=str) + "\n")
        self._lineage_persisted_count = len(self.lineage)
        if self.checkpoint_path:
            self.checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
            self.checkpoint_path.write_text(
                json.dumps(
                    {
                        "status": status,
                        "correlation_id": correlation_id,
                        "context": ctx,
                        "state": state,
                        "lineage": self.lineage,
                        "elapsed_ms": telemetry.e2e_latency_ms,
                        "telemetry": telemetry.to_dict(),
                    },
                    default=str,
                ),
                encoding="utf-8",
            )

    def _metrics(self, status: str, telemetry: RunTelemetry) -> dict:
        metrics_path = self.audit_dir / "metrics.json"
        if metrics_path.exists():
            metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
            if metrics.get("schema_version") != 2:
                metrics = {
                    "schema_version": 2,
                    "legacy_metrics": metrics,
                    "total_runs": 0,
                    "successful_runs": 0,
                    "failed_runs": 0,
                    "stopped_runs": 0,
                    "awaiting_clarification_runs": 0,
                    "awaiting_implementation_runs": 0,
                    "halted_for_approval_runs": 0,
                    "total_retries": 0,
                    "total_rollbacks": 0,
                    "mttr_samples_ms": [],
                    "e2e_latency_samples_ms": [],
                }
        else:
            metrics = {
                "schema_version": 2,
                "total_runs": 0,
                "successful_runs": 0,
                "failed_runs": 0,
                "stopped_runs": 0,
                "awaiting_clarification_runs": 0,
                "awaiting_implementation_runs": 0,
                "halted_for_approval_runs": 0,
                "total_retries": 0,
                "total_rollbacks": 0,
                "mttr_samples_ms": [],
                "e2e_latency_samples_ms": [],
            }
        metrics["total_runs"] = int(metrics.get("total_runs", 0)) + 1
        if status == "completed":
            metrics["successful_runs"] = int(metrics.get("successful_runs", 0)) + 1
        elif status == "stopped":
            metrics["stopped_runs"] = int(metrics.get("stopped_runs", 0)) + 1
        elif status == "awaiting_clarification":
            metrics["awaiting_clarification_runs"] = int(
                metrics.get("awaiting_clarification_runs", 0)
            ) + 1
        elif status == "awaiting_implementation":
            metrics["awaiting_implementation_runs"] = int(
                metrics.get("awaiting_implementation_runs", 0)
            ) + 1
        elif status == "halted_for_approval":
            metrics["halted_for_approval_runs"] = int(
                metrics.get("halted_for_approval_runs", 0)
            ) + 1
        else:
            metrics["failed_runs"] = int(metrics.get("failed_runs", 0)) + 1
        nonterminal_statuses = {
            "stopped",
            "awaiting_clarification",
            "awaiting_implementation",
            "halted_for_approval",
        }
        if status not in nonterminal_statuses:
            metrics.setdefault("mttr_samples_ms", []).extend(
                telemetry.mttr_samples_ms
            )
        metrics["total_retries"] = int(metrics.get("total_retries", 0)) + (
            telemetry.retries - telemetry.prior_retries
        )
        metrics["total_rollbacks"] = int(metrics.get("total_rollbacks", 0)) + (
            telemetry.rollbacks - telemetry.prior_rollbacks
        )
        if status not in nonterminal_statuses:
            metrics.setdefault("e2e_latency_samples_ms", []).append(
                round(telemetry.e2e_latency_ms, 2)
            )
        terminal_runs = metrics["successful_runs"] + metrics["failed_runs"]
        metrics["success_rate"] = (
            round(metrics["successful_runs"] / terminal_runs, 4)
            if terminal_runs
            else 0.0
        )
        metrics["success_rate_denominator"] = terminal_runs
        metrics["success_rate_scope"] = (
            "completed / (completed + terminal failures); excludes stopped, "
            "awaiting clarification/implementation, and approval holds"
        )
        mttr_samples = metrics.get("mttr_samples_ms", [])
        metrics["mttr_ms"] = (
            round(sum(mttr_samples) / len(mttr_samples), 2)
            if mttr_samples
            else 0.0
        )
        latency_samples = metrics["e2e_latency_samples_ms"]
        metrics["average_e2e_latency_ms"] = (
            round(sum(latency_samples) / len(latency_samples), 2)
            if latency_samples
            else 0.0
        )
        metrics["total_e2e_latency_ms"] = round(sum(latency_samples), 2)
        metrics["failed_runs"] = int(metrics.get("failed_runs", 0))
        metrics["successful_runs"] = int(metrics.get("successful_runs", 0))
        metrics_path.parent.mkdir(parents=True, exist_ok=True)
        metrics_path.write_text(json.dumps(metrics, indent=2), encoding="utf-8")
        return {
            key: value
            for key, value in metrics.items()
            if key
            not in {"mttr_samples_ms", "e2e_latency_samples_ms", "legacy_metrics"}
        }

    def run(
        self,
        initial_context: dict,
        resume_state: dict[str, str] | None = None,
        resume_lineage: list[dict] | None = None,
        correlation_id: str | None = None,
        prior_elapsed_ms: float = 0.0,
        prior_retries: int = 0,
        prior_rollbacks: int = 0,
        prior_mttr_samples_ms: list[float] | None = None,
    ) -> dict:
        self._stop_event.clear()
        correlation_id = correlation_id or str(
            initial_context.get("correlation_id") or uuid.uuid4()
        )
        ctx = dict(initial_context)
        initial_snapshot = dict(initial_context)
        self.lineage = list(resume_lineage or [])
        self._lineage_persisted_count = len(self.lineage)
        state = {name: StageStatus.PENDING for name in self.stages}
        if resume_state:
            for name, status in resume_state.items():
                if name in state:
                    resumed_status = StageStatus(status)
                    state[name] = (
                        StageStatus.PENDING
                        if resumed_status
                        in {StageStatus.RUNNING, StageStatus.WAITING_APPROVAL}
                        else resumed_status
                    )
        telemetry = RunTelemetry(
            retries=prior_retries,
            rollbacks=prior_rollbacks,
            prior_elapsed_ms=prior_elapsed_ms,
            prior_retries=prior_retries,
            prior_rollbacks=prior_rollbacks,
            mttr_samples_ms=list(prior_mttr_samples_ms or []),
        )

        def audit_context(context: dict) -> dict:
            safe_context = dict(context)
            patch_spec = safe_context.pop("implementation_patch", None)
            if patch_spec is not None:
                safe_context["implementation_patch_supplied"] = True
            return safe_context

        completed_stages: list[Stage] = [
            self.stages[name]
            for name, value in state.items()
            if value == StageStatus.PASSED and self.stages[name].rollback_handler
        ]

        def finish(status: str, reason: str | None = None) -> dict:
            telemetry.ended_at = time.perf_counter()
            self._append_lineage(
                {
                    "stage": "run",
                    "event": status,
                    "correlation_id": correlation_id,
                    "reason": reason,
                }
            )
            result = {
                "status": status,
                "context": audit_context(ctx),
                "state": {name: value.value for name, value in state.items()},
                "lineage": self.lineage,
                "telemetry": telemetry.to_dict(),
            }
            if reason:
                result["reason"] = reason
            self._write_audit_and_checkpoint(
                correlation_id, result["context"], result["state"], status, telemetry
            )
            result["metrics"] = self._metrics(status, telemetry)
            return result

        allowed, reason = policy_guardrail_gate(ctx)
        if not allowed:
            self._append_lineage(
                {
                    "stage": "entry_gate",
                    "event": "blocked",
                    "reason": reason,
                    "correlation_id": correlation_id,
                }
            )
            return finish("blocked_by_policy", reason)

        while any(
            value
            not in {
                StageStatus.PASSED,
                StageStatus.ROLLED_BACK,
            }
            for value in state.values()
        ):
            if self._stop_event.is_set():
                return finish("stopped")

            ready = [
                stage
                for name, stage in self.stages.items()
                if state[name] == StageStatus.PENDING
                and all(state[dependency] == StageStatus.PASSED for dependency in stage.deps)
            ]
            if not ready:
                pending = [
                    name for name, value in state.items() if value == StageStatus.PENDING
                ]
                if pending:
                    raise RuntimeError(
                        f"No executable ready set; pending stages: {', '.join(pending)}"
                    )
                break

            stage_inputs = {stage.name: dict(ctx) for stage in ready}
            for stage in ready:
                state[stage.name] = StageStatus.RUNNING
                self._append_lineage(
                    {
                        "stage": stage.name,
                        "event": "running",
                        "inputs": audit_context(stage_inputs[stage.name]),
                        "correlation_id": correlation_id,
                    }
                )

            def execute(
                stage: Stage, stage_context: dict
            ) -> tuple[Stage, dict, str | None, list[str], float | None, float | None]:
                stage_context["correlation_id"] = correlation_id
                if stage.entry_gate:
                    allowed_entry, entry_reason = stage.entry_gate(stage_context)
                    if not allowed_entry:
                        return stage, {}, f"entry gate blocked: {entry_reason}", [], None, None
                approved = False
                if stage.requires_approval:
                    approved = self.approval_fn(stage.name, stage_context)
                    self._append_lineage(
                        {
                            "stage": stage.name,
                            "event": "approval_decision",
                            "approved": approved,
                            "approver": stage_context.get(
                                "approval_approver", "operator"
                            ),
                            "reason": stage_context.get(
                                "approval_reason",
                                (
                                    "Approval callback accepted"
                                    if approved
                                    else "Approval callback rejected"
                                ),
                            ),
                            "correlation_id": correlation_id,
                        }
                    )
                    if not approved:
                        return stage, {}, "__APPROVAL_BLOCKED__", [], None, None
                    stage_context["approval_granted"] = True

                retry_errors: list[str] = []
                recovery_started_at: float | None = None

                def validate_output(updates: dict) -> None:
                    allowed_output, output_reason = policy_guardrail_gate(
                        {**stage_context, **updates}
                    )
                    if not allowed_output:
                        raise RuntimeError(output_reason)
                    if stage.exit_gate:
                        exit_ok, exit_reason = stage.exit_gate(
                            {**stage_context, **updates}
                        )
                        if not exit_ok:
                            raise RuntimeError(f"exit gate blocked: {exit_reason}")

                while True:
                    try:
                        updates = stage.handler(dict(stage_context)) or {}
                        if approved:
                            updates["approval_granted"] = True
                        validate_output(updates)
                        recovery_duration_ms = (
                            round(
                                (time.perf_counter() - recovery_started_at) * 1000,
                                2,
                            )
                            if recovery_started_at is not None
                            else None
                        )
                        return (
                            stage,
                            updates,
                            None,
                            retry_errors,
                            recovery_started_at,
                            recovery_duration_ms,
                        )
                    except RuntimeError as exc:
                        if recovery_started_at is None:
                            recovery_started_at = time.perf_counter()
                        if len(retry_errors) < stage.max_retries:
                            retry_errors.append(str(exc))
                            continue
                        if stage.fallback_handler:
                            try:
                                updates = stage.fallback_handler(
                                    dict(stage_context), exc
                                ) or {}
                                validate_output(updates)
                                return (
                                    stage,
                                    updates,
                                    None,
                                    retry_errors,
                                    recovery_started_at,
                                    round(
                                        (time.perf_counter() - recovery_started_at)
                                        * 1000,
                                        2,
                                    ),
                                )
                            except RuntimeError as fallback_error:
                                return (
                                    stage,
                                    {},
                                    f"Fallback failed: {fallback_error}",
                                    retry_errors,
                                    recovery_started_at,
                                    None,
                                )
                        return stage, {}, str(exc), retry_errors, recovery_started_at, None

            with ThreadPoolExecutor(max_workers=max(1, len(ready))) as pool:
                futures = [
                    pool.submit(execute, stage, stage_inputs[stage.name])
                    for stage in ready
                ]
                outcomes = [future.result() for future in as_completed(futures)]

            telemetry.retries += sum(len(outcome[3]) for outcome in outcomes)
            telemetry.mttr_samples_ms.extend(
                outcome[5] for outcome in outcomes if outcome[5] is not None
            )
            for stage, _, _, retry_errors, _, _ in outcomes:
                for attempt, retry_error in enumerate(retry_errors, start=1):
                    self._append_lineage(
                        {
                            "stage": stage.name,
                            "event": "retry",
                            "attempt": attempt,
                            "error": retry_error,
                            "correlation_id": correlation_id,
                        }
                    )

            approval_block = next(
                (outcome for outcome in outcomes if outcome[2] == "__APPROVAL_BLOCKED__"),
                None,
            )
            if approval_block:
                blocked_stage = approval_block[0]
                state[blocked_stage.name] = StageStatus.WAITING_APPROVAL
                self._append_lineage(
                    {
                        "stage": blocked_stage.name,
                        "event": "approval_blocked",
                        "rationale": "Explicit release approval was not provided",
                        "correlation_id": correlation_id,
                    }
                )
                return finish("halted_for_approval")

            failures = [
                outcome
                for outcome in outcomes
                if outcome[2] and outcome[2] != "__APPROVAL_BLOCKED__"
            ]
            if failures:
                failure_reason = failures[0][2]
                failed_stages = [outcome[0] for outcome in failures]
                for stage, updates, error, _, _, _ in outcomes:
                    if error:
                        state[stage.name] = StageStatus.FAILED
                        self._append_lineage(
                            {
                                "stage": stage.name,
                                "event": "failed",
                                "reason": error,
                                "correlation_id": correlation_id,
                            }
                        )
                    else:
                        state[stage.name] = StageStatus.PASSED
                        completed_stages.append(stage)
                        ctx.update(updates)
                        self._append_lineage(
                            {
                                "stage": stage.name,
                                "event": "passed",
                                "inputs": audit_context(stage_inputs[stage.name]),
                                "outputs": audit_context(updates),
                                "rationale": updates.get("rationale"),
                                "correlation_id": correlation_id,
                            }
                        )
                rollback_candidates = [
                    *failed_stages,
                    *reversed(completed_stages),
                ]
                rollback_names: set[str] = set()
                rollback_stages = []
                for stage in rollback_candidates:
                    if stage.name not in rollback_names:
                        rollback_names.add(stage.name)
                        rollback_stages.append(stage)
                rolled_back: list[str] = []
                for rollback_stage in rollback_stages:
                    if rollback_stage.rollback_handler:
                        rollback_updates = rollback_stage.rollback_handler(dict(ctx)) or {}
                        ctx.update(rollback_updates)
                        rolled_back.append(rollback_stage.name)
                    self._append_lineage(
                        {
                            "stage": rollback_stage.name,
                            "event": "rolled_back",
                            "compensated": rollback_stage.rollback_handler is not None,
                            "reason": failure_reason,
                            "correlation_id": correlation_id,
                        }
                    )
                    state[rollback_stage.name] = StageStatus.ROLLED_BACK
                if rolled_back:
                    recovery_finished_at = time.perf_counter()
                    telemetry.mttr_samples_ms.extend(
                        round((recovery_finished_at - outcome[4]) * 1000, 2)
                        for outcome in failures
                        if outcome[4] is not None
                    )
                telemetry.rollbacks += len(rolled_back)
                ctx = {
                    **initial_snapshot,
                    "rolled_back_stages": [
                        stage.name for stage in rollback_stages
                    ],
                }
                return finish("rolled_back", failure_reason)

            needs_replan = False
            stop_after_wave = False
            for stage, updates, _, _, _, _ in outcomes:
                ctx.update(updates)
                if updates.get("awaiting_implementation"):
                    state[stage.name] = StageStatus.PENDING
                    self._append_lineage(
                        {
                            "stage": stage.name,
                            "event": "awaiting_implementation",
                            "outputs": updates,
                            "rationale": updates.get("rationale"),
                            "correlation_id": correlation_id,
                        }
                    )
                    return finish("awaiting_implementation")
                state[stage.name] = StageStatus.PASSED
                completed_stages.append(stage)
                self._append_lineage(
                    {
                        "stage": stage.name,
                        "event": "passed",
                        "inputs": audit_context(stage_inputs[stage.name]),
                        "outputs": audit_context(updates),
                        "rationale": updates.get("rationale"),
                        "correlation_id": correlation_id,
                        "artifact_diffs": {"changed_keys": sorted(updates)},
                    }
                )
                if updates.get("awaiting_clarification"):
                    return finish("awaiting_clarification")
                needs_replan = needs_replan or updates.get("needs_replan") is True
                stop_after_wave = stop_after_wave or (
                    self.stop_after_stage == stage.name
                )

            if needs_replan:
                old_names = list(self.stages)
                if self.replan_fn:
                    replacement = self.replan_fn(dict(ctx), list(self.stages.values()))
                    if not replacement:
                        raise RuntimeError("Dynamic re-planner returned an empty DAG")
                    replacement_by_name = {stage.name: stage for stage in replacement}
                    missing_completed = [
                        name
                        for name, value in state.items()
                        if value == StageStatus.PASSED and name not in replacement_by_name
                    ]
                    if missing_completed:
                        raise RuntimeError(
                            "Dynamic re-planner removed completed stages: "
                            + ", ".join(missing_completed)
                        )
                    self.stages = replacement_by_name
                    self._validate_dag()
                    state = {
                        name: state.get(name, StageStatus.PENDING)
                        for name in self.stages
                    }
                    self._append_lineage(
                        {
                            "stage": "*",
                            "event": "replan",
                            "applied": True,
                            "reason": "needs_replan was requested by an upstream stage",
                            "previous_stages": old_names,
                            "remaining_stages": list(self.stages),
                            "correlation_id": correlation_id,
                        }
                    )
                    ctx["replan_triggered"] = True
                else:
                    self._append_lineage(
                        {
                            "stage": "*",
                            "event": "replan",
                            "applied": False,
                            "reason": "needs_replan was set but no re-planner is configured",
                            "correlation_id": correlation_id,
                        }
                    )

            if stop_after_wave and any(
                value == StageStatus.PENDING for value in state.values()
            ):
                self._stop_event.set()

        if self.final_exit_gate:
            final_ok, final_reason = self.final_exit_gate(dict(ctx))
            if not final_ok:
                self._append_lineage(
                    {
                        "stage": "final_exit_gate",
                        "event": "blocked",
                        "reason": final_reason,
                        "correlation_id": correlation_id,
                    }
                )
                return finish("blocked_by_exit_gate", final_reason)
        self._append_lineage(
            {
                "stage": "final_exit_gate",
                "event": "passed",
                "rationale": "All required execution and governance checks passed",
                "correlation_id": correlation_id,
            }
        )
        return finish("completed")
