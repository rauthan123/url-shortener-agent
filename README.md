# Shortly

FastAPI URL shortener with SQLite and a governed change-orchestration workflow.

## Quick start

```powershell
python -m pip install -e ".[dev]"
python -m pytest -v
python -m ruff check .
$env:ARTIFACT_VIEWER_ENABLED = "true"
python -m uvicorn service.main:app --reload
```

Open `http://127.0.0.1:8000/`.
This opens the Shortly web app, where you can create short links, choose
custom aliases, and view click counts.

## Run a scenario

```powershell
python -m orchestrator.runner --scenario greenfield
python -m orchestrator.runner --scenario brownfield
python -m orchestrator.runner --scenario ambiguous
```

Fixtures in `fixtures/scenarios/` define explicit ACs and pytest mappings.
Clarified requests need repeated `--acceptance-criteria` and
`--acceptance-test "AC-ID=tests/file.py::test_name"` options. Missing, failed,
or skipped mapped tests block verification. Approval is denied by default;
use `--approve` to approve explicitly.

## Pipeline outputs

`<scenario>` is `greenfield`, `brownfield`, or `ambiguous`. Files are written
when their stage runs; see the [artifact guide](docs/test-strategy-and-risks.md#artifact-guide)
for fields, meaning, and generation reasons.

| Stage | Main output |
|---|---|
| Requirements | `artifacts/<scenario>-requirements.json` |
| Plan and design | `artifacts/<scenario>-task-plan.json`, `artifacts/<scenario>-design.json` |
| Brownfield scan | `artifacts/brownfield-impact.json` |
| Implementation | `artifacts/generated/<scenario>-implementation.json` |
| Checks and release | `artifacts/<scenario>-traceability.json`; docs details in `artifacts/generated/<scenario>-docs-check.json` |
| Audit | `artifacts/audit/<correlation-id>.jsonl`, `artifacts/audit/checkpoint-<scenario>.json`, `artifacts/audit/approvals.jsonl`, `artifacts/audit/metrics.json` |
| Scenario verification | `artifacts/scenario-evidence.json` |

The audit JSONL records stage handoffs. The checkpoint stores resumable state;
metrics aggregate run outcomes. See the
[handoff and event guide](docs/architecture.md#stage-handoff).

## Patch boundary

`--apply-patch` generates only the built-in link-expiration change. All patches
are tested in `artifacts/workspaces/<correlation-id>/project/`; the active
source tree is unchanged. Other changes require a supplied
`--implementation-patch <file>` and must be moved into the project separately.

## Configuration

- `URL_SHORTENER_DB` — SQLite path; default: `url_shortener.db`.
- `PUBLIC_BASE_URL` — optional public URL; default: request base URL.
- `RATE_LIMIT_PER_MINUTE` — per-client limit; default: `120`.
- `ARTIFACT_VIEWER_ENABLED` — enables the read-only artifact UI/API; default: off.

Docker persists the database and mounts `artifacts/` read-only for browsing.
The viewer is enabled in Compose and the app port is bound to localhost; do not
enable it on a publicly reachable service because audit files can contain
requirements, paths, errors, and proposed source changes.

## Guides

- [Architecture, handoffs, and audit events](docs/architecture.md)
- [Tests, artifacts, failures, and metrics](docs/test-strategy-and-risks.md)
- [End-to-end scenario verification](scripts/verify_scenarios.py)
