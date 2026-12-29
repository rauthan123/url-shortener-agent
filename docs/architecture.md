# Architecture

## System

```text
Client -> FastAPI -> SQLite
Scenario CLI -> governed DAG -> parallel checks -> approval -> audit
```

- `service/main.py` — URL creation, redirects, analytics, validation.
- `orchestrator/graph.py` — stage scheduling, retries, rollback, resume.
- `orchestrator/gates.py`, `approvals/store.py` — policy and durable decisions.

## Flow and outputs

Requirements -> plan -> design -> optional Brownfield scan -> implementation
-> parallel checks -> traceability -> approval and release.

| Stage | Main output |
|---|---|
| Requirements / plan / design | `artifacts/<scenario>-requirements.json`, `artifacts/<scenario>-task-plan.json`, `artifacts/<scenario>-design.json` |
| Brownfield scan | `artifacts/brownfield-impact.json` |
| Implementation | `artifacts/generated/<scenario>-implementation.json` |
| Checks / release | `artifacts/<scenario>-traceability.json`; docs report: `artifacts/generated/<scenario>-docs-check.json` |
| Run audit | `artifacts/audit/<correlation-id>.jsonl`, `artifacts/audit/checkpoint-<scenario>.json`, `artifacts/audit/approvals.jsonl`, `artifacts/audit/metrics.json` |
| Scenario verification | `artifacts/scenario-evidence.json` |

Each file is written when its stage runs. The
[artifact guide](test-strategy-and-risks.md#artifact-guide) explains fields
and purpose.

## Stage handoff

A ready stage receives a copy of the current shared context. On success, its
returned `updates` are merged with `ctx.update(updates)`; dependent stages
receive that updated context. Failed stages do not contribute updates.

Stages in the same parallel wave start from the same pre-wave context. They
cannot see one another's outputs; successful outputs are merged before
dependent stages start.

Follow a handoff in `artifacts/audit/<correlation-id>.jsonl`: compare an
upstream `passed.outputs` with the dependent stage's `running.inputs`, using
the `correlation_id`. The checkpoint stores context, stage state, and lineage.
After rollback, its context is reset to the pre-run context plus
`rolled_back_stages`.

## Audit events

Each JSONL event has a `correlation_id`; stage events also have a `stage`.

| Event | Meaning |
|---|---|
| `running` / `passed` | Stage starts with `inputs` / succeeds with `outputs` and rationale. |
| `retry` / `failed` | Retryable error and attempt / terminal stage error or entry-gate rejection. |
| `rolled_back` | Rollback candidate; `compensated` shows whether a handler actually ran. |
| `approval_decision` / `approval_blocked` | Approval result / release stopped after denial. |
| `awaiting_implementation` | Work waits for a patch or implementation. |
| `replan` | DAG is rebuilt; `applied` and stage lists show the result. |
| `blocked` | Policy entry or final exit gate rejects the run. |
| `run` | Terminal status: `completed`, `stopped`, `awaiting_clarification`, `awaiting_implementation`, `halted_for_approval`, `rolled_back`, `blocked_by_policy`, or `blocked_by_exit_gate`. |

Clarification appears as a requirements `passed` event requesting details,
then a run-level `awaiting_clarification`. Approval denial emits both decision
events. The default runner has no fallback handlers. Uncaught exceptions can
end a run before its terminal event or checkpoint is written.

Other durable records:

| File | Purpose |
|---|---|
| `artifacts/audit/approvals.jsonl` | Append-only decisions, including denials. |
| `artifacts/audit/checkpoint-<scenario>.json` | Latest resumable state and telemetry. |
| `artifacts/audit/metrics.json` | Aggregate outcomes, retries, rollbacks, and latency. |
| `artifacts/scenario-evidence.json` | Seven CLI flows and expected-artifact results. |

Older `artifacts/<scenario>.json` and `artifacts/task-plan-<scenario>.json`
files are legacy snapshots, not current logs. See the
[artifact guide](test-strategy-and-risks.md#artifact-guide).

## Gates and patch boundary

All mapped AC tests, the full pytest suite, Ruff, security checks, and docs
checks must pass before release. Missing, failed, or skipped AC tests block it.
Approval is deny-by-default; `--approve` is explicit.

`--apply-patch` supports only built-in link expiration. It writes a patch spec
and applies changes only in `artifacts/workspaces/<correlation-id>/project/`;
the active source tree is unchanged. Other changes require a supplied
`--implementation-patch <file>` with exact `.py` replacements under
`approvals/`, `orchestrator/`, `service/`, or `tests/`, including test coverage.
All patches are validated in isolation; adopting them requires a separate
manual change.

Brownfield analysis is static and may miss dynamic dispatch, reflection, or
runtime-generated SQL. Rate limits and approvals are process-local.
