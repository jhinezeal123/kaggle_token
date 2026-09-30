# AI Lab Agent Platform — draft foundation

This directory is the migration target for turning the current multi-account Kaggle
manager into a team-oriented experiment automation platform.

The legacy files at repository root are intentionally unchanged. The first provider
adapter calls the existing `kaggle_pool.py`, so the migration can be incremental.

## What already works in this draft

- domain entities for workspace, idea, experiment, run, artifact, comment and agent task;
- explicit run state machine;
- narrow ports for compute, repositories, jobs, events, source control, tracking, artifact
  storage, LLM and agent roles;
- application services for workspaces, experiments, runs and collaboration;
- in-memory repositories/event store/job queue for local development and tests;
- Kaggle compute adapter over the current implementation;
- background worker loop for submit/poll/cancel;
- notebook heartbeat endpoint for progress, ETA, metrics and notes;
- event history + WebSocket stream;
- thin MCP facade at application level;
- React dashboard draft showing running jobs/history/compute accounts;
- PostgreSQL schema draft for durable history and team collaboration.

## Quick start

```bash
python -m pip install -r requirements-platform.txt
python -m uvicorn agent_platform.apps.api.main:app --host 127.0.0.1 --port 8780
```

Create a workspace:

```bash
curl -X POST http://127.0.0.1:8780/v1/workspaces \
  -H "content-type: application/json" \
  -d '{"name":"Competition A","slug":"competition-a","actor_id":"zeal"}'
```

Frontend:

```bash
cd agent_platform/frontend
npm install
npm run dev
```

MCP:

```bash
set AGENT_PLATFORM_API=http://127.0.0.1:8780
python -m agent_platform.apps.mcp.server
```

## Notebook telemetry

A training notebook can report progress independently of Kaggle/W&B:

```python
from agent_platform.sdk import NotebookReporter

reporter = NotebookReporter.from_env()
reporter.report(
    current=430,
    total=1000,
    eta_seconds=720,
    metrics={"cv": 0.8241, "loss": 0.113},
    primary_metric="cv",
    notes="full fold 0; no synthetic data",
)
```

The execution adapter is responsible for injecting `AI_LAB_API` and `AI_LAB_RUN_ID`
when remote networking permits it. For providers where inbound/local API access is not
possible, a tracker/log collector adapter will translate provider telemetry into the same
`RunService.heartbeat()` contract.

## Current deliberate limitations

- persistence defaults to memory and resets on API restart;
- natural-language `/v1/commands` is disabled until concrete CoordinatorAgent/CodeAgent
  adapters are selected;
- authentication/RBAC is not implemented yet;
- W&B/GitHub/Notion are contracts/design decisions only in this PR;
- Colab SSH and Vast.ai providers are intentionally not stubbed with fake behavior.

See `docs/ARCHITECTURE.md` and `docs/MIGRATION.md`.
