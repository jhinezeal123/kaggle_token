# AI Experiment Workspace — local M2 checkpoint

M1 implements durable SQLite storage and the single-app coordinator lifecycle. M2 adds the project-scoped CLI, immutable workload bundles, bounded local CPU execution, and the desktop workbench. The accepted target is in [ARCHITECTURE_PROPOSAL.md](docs/ARCHITECTURE_PROPOSAL.md); exact checkpoints and evidence are in [IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md).

Operator runbook — setup, start/stop, status, accounts and policies, troubleshooting, and backup/restore (including what a backup does not contain): [docs/OPERATIONS.md](docs/OPERATIONS.md).

Product development now targets the [AI-Scientist-v2 fork](https://github.com/jhinezeal123/AI-Scientist-v2); this repository is a source for Codex/Kaggle integrations and prior research. The local customization plan is in [AI-Scientist-v2/docs/customization](../../AI-Scientist-v2/docs/customization/CUSTOMIZATION_PLAN.md).
Current product needs and constraints: [docs/DESIGN_BRIEF.md](docs/DESIGN_BRIEF.md) — a local General Implementation Agent, with a first real Codex-to-Kaggle GUI journey targeted in under 8 hours.
Delivery roadmap: [docs/COMPLETION_ROADMAP.md](docs/COMPLETION_ROADMAP.md) — first usable journey, then a complete personal workflow, then a 3–4 person team. Each stage still requires actual usage evidence; these documents are plans, not completed-work claims.
Prior-art and reuse research: [docs/REUSE_RESEARCH.md](docs/REUSE_RESEARCH.md) — source-pinned comparisons, licenses, and concrete reuse decisions for V0 and later personal development; integrations remain to be validated.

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

## Kaggle owner setup gate (read-only identity check)

The Kaggle gate is disabled by default. First use the existing account setup flow in this M3 worktree to register the intended username in the ignored project `accounts.json` and its matching ignored token file such as `alice.txt`. Preserve other registry entries when updating it. Do not paste the token into chat, command arguments, or a committed file. Replace `alice.txt` below with that existing canonical account filename. `gate-status` reads local files only. `verify` makes one bounded read-only token identity request and stores only a credential hash and verified username under the ignored directory beside the configured catalog (default `.runtime\platform`); it does not upload a notebook or consume run quota:

```powershell
ailab kaggle gate-status
ailab kaggle verify alice.txt
ailab kaggle gate-status
```

Share only the redacted result fields `verified`, `account_ref`, `username` and the gate status. The disabled runtime-discovery draft for this checkpoint uses one run, private CPU, built-in synthetic Training, 20 steps, seed 17, preflight, 60 seconds, 1 MB package/output, and no dependencies, internet, competitions or datasets. It exists to observe the actual Kaggle Python version; it does not guess a runtime. The generated review notebook is under ignored `.runtime\m3-g1-review` and has not been uploaded.

The gate stays disabled until a separate owner authorization. After that authorization, stop any already-running coordinator first: the Kaggle adapter reads its launch policy when the app starts. Configure the one-run policy, then start a fresh scoped API/coordinator process before submitting the run. If a scoped server is already running when policy changes, restart that owned process before continuing. The exact probe setup and normal durable run path are:

```powershell
ailab kaggle gate-configure iyppxm.txt --max-runs 1 --max-runtime-seconds 60 --max-package-bytes 1000000 --target-python discover --enable --authorize-launch
# Start the scoped API/coordinator in a new PowerShell window after enabling the gate.
$workspaceId = "EXISTING_PROBE_WORKSPACE_ID"
ailab workspace use $workspaceId
$experimentId = "EXISTING_PROBE_EXPERIMENT_ID"
ailab run start $experimentId --provider kaggle --account-ref iyppxm.txt --steps 20 --seed 17 --preflight
```

Use an existing experiment configured with the built-in `training.linear_synthetic` recipe and the pinned synthetic MSE evaluation contract. `run start` creates the regular SQLite run/job/event intent; the worker then rechecks the gate immediately before the single `SAVE_AND_RUN_ALL` request. A queued run can wait for a worker and the 60-second limit applies to provider execution, not queue delay. If submission becomes ambiguous, stop and reconcile that exact attempt; never repeat the launch. The one-run policy is consumed even if the save response is lost. No diagnostic command is being run now. Remote cancellation/checkpoint collection and the later completion/cancel smoke are still pending implementation and independent review; they need a separate bounded authorization after the diagnostic.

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
