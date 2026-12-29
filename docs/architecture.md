# Architecture Overview

## Components
- **Service Layer (`service/main.py`)**: FastAPI endpoints for URL creation, idempotency, redirect, and click statistics.
- **Governance & Policy (`orchestrator/gates.py`, `approvals/store.py`)**: Entry/exit policy guardrails and HITL approval records.
- **Orchestration Engine (`orchestrator/graph.py`, `orchestrator/runner.py`)**: Dependency-aware stage runner with checkpoints, bounded retries, rollback, decision lineage, and latency/retry/rollback telemetry.
