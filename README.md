# Agentic Software Engineering System — URL Shortener

Runnable end-to-end prototype featuring:
- **URL Shortener Service** (`service/main.py`): create short URLs, idempotency keys, custom aliases, 307 redirects, click analytics.
- **Governed Orchestrator** (`orchestrator/graph.py`, `gates.py`, `telemetry.py`, `runner.py`): explicit DAG, entry/exit gates, policy guardrails, HITL approval checkpoints, bounded retries, rollback, decision lineage, and reliability telemetry.
- **Scenario Fixtures** (`fixtures/scenarios/`): Greenfield, Brownfield, and Ambiguous runs.

## Quick Start (Windows PowerShell)

```powershell
cd C:\Users\Rajendra Rauthan\Projects\url-shortener-agent
python -m venv .venv
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
..\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
pytest -v
```

## Run the API Server

```powershell
uvicorn service.main:app --reload
```

Open `http://127.0.0.1:8000/` for the URL-shortener UI. It supports custom
aliases, optional idempotency keys, copying short links, and viewing click
statistics. Recent links are saved in the browser; `/docs` remains available
for the API documentation.

## Run Orchestrator Scenarios

```powershell
python -m orchestrator.runner --scenario greenfield
python -m orchestrator.runner --scenario brownfield
python -m orchestrator.runner --scenario ambiguous
```
