# AI Experiment Workspace — local M2 checkpoint

M1 implements durable SQLite storage and the single-app coordinator lifecycle. M2 adds the project-scoped CLI, immutable workload bundles, bounded local CPU execution, and the desktop workbench. The accepted target is in [ARCHITECTURE_PROPOSAL.md](docs/ARCHITECTURE_PROPOSAL.md); exact checkpoints and evidence are in [IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md).

## Current behavior

- SQLite catalog plus one generated database file per workspace; app-managed `PRAGMA user_version` migrations.
- Run, job and event intent commits atomically, with idempotency and optimistic concurrency.
- One OS-held coordinator lock and one scheduler lifecycle per running app. Interrupted/ambiguous submissions remain visible and are never blindly retried.
- API serves the built GUI from the same origin. Local CPU launches execute hash-pinned bundles through an OS-contained supervisor; Kaggle/cloud providers remain unavailable and are rejected.
- Local identity is restricted to loopback. Legacy OAuth/authentication code is transitional; shared access has not been accepted or validated and is scheduled for replacement by the M5 Tailscale identity gate.
- Existing Kaggle entrypoints remain in the repository; this checkpoint does not call Kaggle or make external training claims.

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

## Project-scoped CLI quickstart

The CLI uses the running local API. It does not start a scheduler when imported or when a command exits. To add the `ailab` function to only the current PowerShell session, from the repository root:

```powershell
. .\agent_platform\enter.ps1
ailab status
ailab workspace list
ailab workspace create "Local experiments" local-experiments
ailab workspace use <WORKSPACE_ID>
```

Copy the ID printed by `workspace list` or `workspace create` in place of `<WORKSPACE_ID>`. The selected workspace and API URL are stored in the ignored project `.runtime\ailab.json`; `--project <REPOSITORY_ROOT>` can select a project explicitly. Start the app in a separate PowerShell window if it is not already running:

```powershell
# In a second PowerShell window, from the repository root:
. .\agent_platform\enter.ps1
ailab serve
```

`serve` owns the foreground app until Ctrl+C. Create an experiment in the GUI at http://127.0.0.1:8780, using either **CPU training · synthetic sample** (`training.linear_synthetic`) or **CSV processing · local sample** (`etc.processing_csv`). The Training sample is synthetic and is clearly identified in its result; it is not a competition score. For ETC, choose EDA, Processing, Testing or Other when saving the experiment. Then use that experiment's ID for CLI runs:

```powershell
ailab runs list
ailab run start <EXPERIMENT_ID>
ailab runs list --watch
ailab run show <RUN_ID>
ailab run logs <RUN_ID> --follow
ailab run cancel <RUN_ID>
ailab run resume <CANCELLED_OR_FAILED_RUN_ID>
ailab run diff <OLDER_RUN_ID> <NEWER_RUN_ID>
```

Ctrl+C exits `runs list --watch` or `run logs --follow`; it does not cancel the run. Resume is available only when the selected stopped run has a verified compatible checkpoint. `run start` uses the experiment's saved recipe, subtype and settings unless an explicit option such as `--steps`, `--seed`, `--no-preflight` or `--task-subtype` overrides it. Unsupported providers and experiments without an executable local recipe are rejected before a run is persisted. Prefix a command with `ailab --json` for machine-readable output, for example `ailab --json runs list`.

Research requests can be recorded and inspected, but this checkpoint has no agent CLI adapter. Without an installed, authorized agent profile, `ask` returns a durable `WAITING_USER` request with the missing profile/action; it does not claim to have researched or generated work:

```powershell
ailab ask "Compare two local preprocessing approaches" --type Processing
ailab requests list
ailab request show <REQUEST_ID>
```

When finished, remove the function from this shell with `. .\agent_platform\exit.ps1`. This does not change the user or machine PATH, PowerShell profile, or another project's environment.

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

Optional desktop browser acceptance starts a separate API process backed by disposable SQLite and runs an actual local CPU job. Playwright is a QA-only dependency; it is not required at runtime:

```powershell
.\.venv\Scripts\python.exe -m pip install "playwright>=1.51,<2"
.\.venv\Scripts\python.exe -m agent_platform.tests.browser_smoke --api-python .venv/Scripts/python.exe --browser-channel msedge --width 1440
```

If Edge is unavailable, install Playwright Chromium and omit `--browser-channel`. `--browser-executable` selects an explicit desktop browser; `--width` accepts 1366 or 1440. Screenshots are written under `.runtime/browser-smoke`. The harness does not perform mobile acceptance.

## Next checkpoints

[TEAM_LOGIN_SETUP.md](docs/TEAM_LOGIN_SETUP.md) records live team-access setup. Later checkpoints add provider and agent integrations. No external training or provider success is simulated by this local app.
