# Test Strategy

## Run checks

```powershell
python -m pytest -v
python -m ruff check .
python scripts/verify_scenarios.py
```

The scenario script runs seven CLI flows and writes
`artifacts/scenario-evidence.json`.

## Release gates

- Every AC must map to pytest node IDs.
- Clarified requirements need explicit ACs and mappings.
- The full suite and every mapped test must pass; missing, failed, or skipped
  mapped tests block release.
- Ruff, security checks, docs checks, traceability, and explicit approval are
  also required.

## Failure and recovery

Stages retry `RuntimeError`s twice (three attempts total); entry-gate rejection
is immediate. No pipeline fallback handlers are configured.

| Failure | Result |
|---|---|
| Requirements, plan, or design | Exhausted failure returns `rolled_back`; prior reports may remain. |
| Implementation | Rollback removes the isolated workspace/diff and restores or removes the implementation record. A generated patch spec may remain. |
| Tests, lint, security, or docs | Checks run in parallel. Failure blocks join, traceability, and release; implementation rollback runs. Temporary JUnit output is deleted. |

Use the JSON `status` and correlation ID; handled failures may still return a
zero process exit code. Inspect the audit JSONL and checkpoint for retry,
failure, and rollback events. Rollback events may have `compensated: false`;
only actual rollback handlers count in `total_rollbacks`. Restart a
`rolled_back` run fresh. `--resume` is for stopped or awaiting states.
If failure occurs before traceability, an older traceability report may remain;
use the current correlation ID to identify the active run.

Unexpected exception types may escape without a structured run result.
Clarification waits, implementation waits, and approval holds are not failures.

## Artifact guide

`<scenario>` is `greenfield`, `brownfield`, or `ambiguous`;
`<correlation-id>` identifies a run. Paths below describe current artifacts;
stage reports are refreshed when that stage runs.

| File or pattern | Inspect | Purpose |
|---|---|---|
| `artifacts/<scenario>-requirements.json` | ACs, test mappings, `missing_*`, `status` | Captures normalized scope and readiness. |
| `artifacts/<scenario>-task-plan.json` | Tasks, dependencies, AC IDs, affected/test files | Shows work breakdown and trace links. |
| `artifacts/<scenario>-design.json` | Components, branches, release gate | Records the proposed solution. |
| `artifacts/brownfield-impact.json` | Impacted modules/APIs, evidence, data flows, limitations | Static Brownfield impact report; Brownfield only. |
| `artifacts/generated/<scenario>-implementation.json` | `source_change.status`, changed files, evidence | Records implementation outcome and supporting evidence. |
| `artifacts/generated/<scenario>-<correlation-id>-implementation.patch.json` / `artifacts/generated/<scenario>-<correlation-id>-implementation.diff` | Patch `path`/`before`/`after`; unified diff | Reviewable patch spec and applied change. |
| `artifacts/generated/<scenario>-implementation.json.bak` | Previous implementation record | Rollback backup, created when a record already exists. |
| `artifacts/generated/<scenario>-docs-check.json` | Checked files and status | Evidence that required docs exist. |
| `artifacts/<scenario>-traceability.json` | Per-AC results, branch statuses, approval | Main record for verification and release outcome. |
| `artifacts/audit/<correlation-id>.jsonl` | Stage, event, inputs, outputs, reason | Append-only run and handoff history. |
| `artifacts/audit/checkpoint-<scenario>.json` | Status, context, state, lineage, telemetry | Latest resumable snapshot; overwritten per scenario. |
| `artifacts/audit/approvals.jsonl` | Decision, approver, reason, timestamp | Append-only approval history, including denials. |
| `artifacts/audit/metrics.json` | Counters, rate scope, retry/rollback totals, samples | Reliability aggregates across scenarios. |
| `artifacts/scenario-evidence.json` | Flow results, expected/missing files | Output of the end-to-end scenario script. |
| `artifacts/workspaces/<correlation-id>/project/` | Changed source and tests | Isolated patch/test copy; other files are copied inputs and caches. |
| `<execution-root>/.pytest_cache/ac-results-<correlation-id>.xml` | JUnit cases and outcomes | Temporary AC-test verification report; deleted after use. |

`artifacts/<scenario>.json` and `artifacts/task-plan-<scenario>.json` are
legacy snapshots, not current runner outputs.

## Test locations

Scenario ACs and selectors are in `fixtures/scenarios/*.json`.

| Scenario | Pytest coverage |
|---|---|
| Greenfield | `tests/test_shortener.py::test_reshorten_preserves_click_count` covers all three ACs. |
| Brownfield | `tests/test_shortener.py::test_idempotency_replay_and_mismatch`; `tests/test_orchestrator.py` covers approval and verification gates. |
| Ambiguous | `tests/test_orchestrator.py::test_ambiguous_scenario_waits_for_clarification` and `test_clarified_ambiguous_scenario_requires_criteria_and_test_mappings`. |
| Link expiration | `scripts/verify_scenarios.py` supplies three ACs. `orchestrator/codegen.py` adds their tests to the isolated workspace, not the active test file. |

`tests/test_orchestrator.py` also enforces explicit mappings and blocks missing,
failed, or skipped AC tests.

## Metrics

`artifacts/audit/metrics.json` aggregates all scenarios. Compare rates only
with their denominator and scope.

- `success_rate` = completed / (completed + terminal failures); waits and
  approval holds are excluded.
- `total_runs` counts CLI attempts; a resume is another attempt.
- `total_retries` counts extra attempts; `total_rollbacks` counts compensation
  handlers actually invoked.
- `mttr_ms` is mean failure-to-recovery or compensation time.
- `average_e2e_latency_ms` and `total_e2e_latency_ms` summarize terminal runs.
  Inspect `mttr_samples_ms` and `e2e_latency_samples_ms`; durations use
  milliseconds.

## Limits

Brownfield analysis is static and may miss dynamic dispatch, reflection,
external services, and runtime SQL. Rate limits and approvals are
process-local. See [architecture](architecture.md) for stage handoffs, JSONL
events, and patch boundaries.
