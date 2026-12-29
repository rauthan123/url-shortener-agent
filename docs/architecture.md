# Architecture Overview

## Component Diagram

```text
Browser / API Client
        |
        v
FastAPI Service -> SQLite (urls, idempotency)
        |
        v
Static UI

Scenario/CLI
        |
        v
Dynamic DAG -> Entry gates -> Parallel stage runner -> Exit gates
        |                |                               |
        v                v                               v
Approval store     Policy guardrails              Final exit gate
        |
        v
Checkpoints + JSONL lineage + aggregate metrics
```

## Components
- **Service Layer (`service/main.py`)**: FastAPI endpoints, Pydantic validation, SQLite persistence, SSRF protection, idempotency, rate limiting, redirects, and statistics.
- **Governance & Policy (`orchestrator/gates.py`, `approvals/store.py`)**: Global and per-stage entry/exit criteria, policy guardrails, and durable approval decisions.
- **Orchestration Engine (`orchestrator/graph.py`, `orchestrator/runner.py`)**: Validated DAG, dynamic task decomposition, parallel ready-stage execution, join barriers, bounded retries/fallback/rollback, stop/resume checkpoints, approval gates, and decision lineage.

## Control Flow
1. The runner validates every dependency and rejects unknown dependencies or cycles before execution.
2. The engine executes every currently ready stage; independent stages run concurrently and a stage starts only after all declared dependencies pass.
3. Entry gates and approval checks run before handlers. Exit gates and policy checks run after handlers.
4. Failures retry within configured bounds, then use a fallback or compensate and roll back. A stop writes checkpoint state.
5. The final exit gate must pass before the run is marked completed.

## Key Decisions and Trade-offs
- SQLite is intentionally used instead of an external database to keep the prototype portable and restart-safe.
- ThreadPoolExecutor provides portable parallel stage execution; shared context is merged only after futures complete.
- Rate limiting is process-local and therefore suitable for this prototype, not a distributed deployment.
- Approval is deny-by-default for release; `--approve` is explicit, and interactive mode requires terminal confirmation.
- Durable audit output favors reviewability and portability over a centralized observability backend.
