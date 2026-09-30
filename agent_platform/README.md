# AI Experiment Workspace — M1 SQLite foundation

M1 implements durable local SQLite storage and the single-app coordinator lifecycle. The accepted target is in [ARCHITECTURE_PROPOSAL.md](docs/ARCHITECTURE_PROPOSAL.md); exact checkpoints and evidence are in [IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md). Local notebook execution, CLI and provider submission remain later work.

## Current behavior

- SQLite catalog plus one generated database file per workspace; app-managed `PRAGMA user_version` migrations.
- Run, job and event intent commits atomically, with idempotency and optimistic concurrency.
- One OS-held coordinator lock and one scheduler lifecycle per running app. Interrupted/ambiguous submissions remain visible and are never blindly retried.
- API serves the built GUI from the same origin. Launch stores a `QUEUED` intent; no provider or notebook is executed.
- Local identity is restricted to loopback. Optional team OAuth remains available but still needs live deployment validation.
- Existing Kaggle entrypoints remain in the repository; production execution is disabled pending M2/M3.

## Run locally on Windows

Requires Python 3.12+ and Node 20.19+ or 22.12+. SQLite ships with Python; no database service is needed. From the repository root:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-platform.txt
.\.venv\Scripts\python.exe -m agent_platform.apps.setup_local
Push-Location agent_platform/frontend
npm.cmd ci --include=optional
npm.cmd run build
Pop-Location
.\.venv\Scripts\python.exe -m agent_platform.apps.api
```

Open http://127.0.0.1:8780. The app stores its catalog and workspace files under `.runtime/platform`; back these up together to retain history. `.env.platform` contains local settings, not credentials, and is ignored by Git. Team mode must not use the loopback local identity behind a shared reverse proxy.

For frontend development, run `npm.cmd run dev` in `agent_platform/frontend`; Vite binds to loopback port 5173.

## API and MCP

Workspace routes use `/v1/workspaces/{workspace_id}/...`. The API derives the actor from the local connection or authenticated session. Launch accepts `Idempotency-Key`; reuse the same key only for the same launch intent.

```powershell
$body = @{name="Competition A"; slug="competition-a"} | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8780/v1/workspaces -ContentType application/json -Body $body
.\.venv\Scripts\python.exe -m agent_platform.apps.mcp.server
```

MCP calls the local API on port 8780 by default. Team login for MCP has no separate flow; a client must provide a valid session and CSRF token. Do not share session cookies or commit them.

## Validation

Platform tests use real temporary SQLite files and never open a user's database:

```powershell
.\.venv\Scripts\python.exe -m pytest -q agent_platform/tests
.\.venv\Scripts\python.exe -m compileall -q agent_platform
```

Optional browser acceptance starts a separate API process backed by a disposable SQLite directory:

```powershell
.\.venv\Scripts\python.exe -m pip install "playwright>=1.51,<2"
.\.venv\Scripts\python.exe -m agent_platform.tests.browser_smoke --browser-channel msedge
```

If Edge is unavailable, install Playwright Chromium and omit `--browser-channel`. Logs and screenshots are written under `.runtime/browser-smoke`.

## Next checkpoints

[TEAM_LOGIN_SETUP.md](docs/TEAM_LOGIN_SETUP.md) records live team-access setup. M2 adds local execution and CLI; later checkpoints add provider integrations. No external training or provider success is simulated by this M1 app.
