Shared implementation objective for the AI Experiment Workspace, sized for a 3â€“4 person team. Owner selected Python, one existing coordinator PC, SQLite instead of PostgreSQL, project-scoped CLI, shared GUI and paid/education Notion. No rented coordinator host or database service is required.

## Canonical review material

- [Architecture proposal â€” revision 4](https://github.com/jhinezeal123/kaggle_token/blob/draft/agent-platform-foundation/agent_platform/docs/ARCHITECTURE_PROPOSAL.md)
- [Runtime/integration contracts and KRun review](https://github.com/jhinezeal123/kaggle_token/blob/draft/agent-platform-foundation/agent_platform/docs/RUNTIME_AND_INTEGRATIONS.md)
- [Agent checklist, validation evidence and manual gates](https://github.com/jhinezeal123/kaggle_token/blob/draft/agent-platform-foundation/agent_platform/docs/IMPLEMENTATION_PLAN.md)
- [UI specification and preview images](https://github.com/jhinezeal123/kaggle_token/blob/draft/agent-platform-foundation/agent_platform/docs/UI_SPEC.md)
- [Repository implementation rules](https://github.com/jhinezeal123/kaggle_token/blob/draft/agent-platform-foundation/AGENTS.md)
- Implementation/review PR: #1.

The owner accepted the revision 4 target on 2026-09-30. Technical details review remains open. Earlier PostgreSQL/OAuth architecture and its setup gate are historical when they conflict with the revised owner constraints.

## Direction

One modular monolith, one scheduler and one shared API. Four application modules: Workspace, Research, Runs and Accounts. Narrow `NotebookEnv`/`AgentRuntime` contracts with concrete adapters in bootstrap. SQLite catalog plus a file per competition, artifacts in local files; no Docker/Redis/Celery/workflow framework.

Generated config/install/run/result notebook cells, pinned Python project bundle, Training/ETC schemas, bounded preflight and full recipe checkpoints. Cross-provider continuation means a verified durable checkpoint and a new fixed-identity attempt, with source termination, compatibility and destination budget checked.

GUI contains experiments, resources/accounts and settings with immediate pending/errors. Account/run reads use snapshots; logs use persisted delta cursors. W&B is read privately by the backend. SQLite owns run state/results, Notion syncs the same run IDs and team notes/discussion with conflicts and collapsed batched logs.

Tailscale Serve grants access only to the dashboard. API roles/workspace/account grants apply to GUI/CLI/MCP. Other members' arbitrary code cannot execute on the coordinator by default. Agent CLIs run through tested ACP/headless adapters or an explicitly started member-local connector.

## Checkpoints

- [x] Publish owner constraints, revision 4 specification/checklist, KRun/multi-agent source research and labelled UI prototype.
- [ ] Review revision 4 technical details.
- [x] M1: durable SQLite files, atomic run/job/event transactions, one app and restart/isolation acceptance.
- [x] M2: integrated GUI, scoped CLI, real local template/preflight/checkpoint/Training/ETC execution.
- [ ] M3: Kaggle/accounts parity, exact lifecycle, persisted delta logs, measured provider latency/recovery.
- [ ] M4: real agent-driven code change, controlled run and evidence-based report; two actual agent CLIs.
- [ ] M5 overall: private team access, W&B/Notion, conflicts/history, and remaining operator docs (offline backup/restore and local Markdown export sub-checkpoints are accepted).
- [ ] Optional: real SSH/Colab bridge/Vast targets and verified resume chains after access/budget exists.

## Evidence and limits

Revision 4 standalone Edge UI prototype: **37 checks passed** (navigation, Training/ETC, pending feedback, collapsed/demo-delta logs, keyboard/focus, plain-text comments, dark/light and widths 320â€“1440 px). Visual screenshots reviewed; no external requests or provider calls. `git diff --check` passed.

Current source at `origin/main` implements M1 and M2; the repository checklist records their real SQLite, restart/isolation, local API/CLI/GUI, preflight, checkpoint, Training/ETC, output validation and browser/build evidence. Historical commit [61d3e99](https://github.com/jhinezeal123/kaggle_token/commit/61d3e99555fccb80569cd32d6d3c46a38bcb87e1) and its PostgreSQL CI predate that implementation and are retained as historical context.

## Current implementation status (2026-10-02)

M1 and M2 are complete at `origin/main` (`e1a7b257c10a3369279778cb3ffa7eac4f977f36`). The platform uses SQLite files and a single coordinator; the GUI, scoped CLI, local CPU Training/ETC runners, preflight, checkpoints, output validation and report flow have real local acceptance evidence in `agent_platform/docs/IMPLEMENTATION_PLAN.md`. A local run is user-runnable; no hosted or paid compute is required for this preview.

M3 is partial. One explicitly approved private CPU synthetic Kaggle diagnostic run (`run_ff6420bb2f54480e81839ea582ed0e6f`) actually reached `SUCCEEDED`, yielded 17 terminal session log records and collected all 7 required protected outputs, including `checkpoint.json` with its hash. The one-run gate is now disabled and consumed (`max_runs=1`, `used_runs=1`, `remaining_runs=0`). M3 still needs verified cancellation and stopped-checkpoint recovery, full live-notebook log acceptance and complete before/after provider latency/parity evidence. Keep the Kaggle gate closed.

M4 remains partial. This commit publishes the locally verified native Codex request/runtime boundary: the profile stays disabled by default, and the owner-approved profile uses `gpt-6-luna` at `max` with a 5-minute / 0-repair cap. Same-key/same-intent requests replay the saved record; changed intent conflicts, dispatch claims are atomic, and restart quarantines pending/running work. No real research-stage agent call, code change, controlled run or evidence-based report passed acceptance. A separate one-time owner-approved no-tool ping used low effort; its final text was discarded/redacted and remains unverified. M5 team access and live W&B/Notion integrations, conflict handling and broader operator docs remain open; offline backup/restore and local Markdown export sub-checkpoints are accepted. Optional providers remain unimplemented.
## Human gates

At the actual dependent checkpoint: team Tailscale login/Serve/grants; Kaggle account/data/quota/smoke authorization; actual agent CLI login/profile or model endpoint/budget; Notion integration/data-source/comment grants; W&B key/project/storage. Restricted OS identity is required before executing other members' code locally; any paid destination needs an explicit budget.

Finish independent local work first. Record exact commands and evidence; real temporary SQLite files are mandatory. Skips, fixture metrics or simulated provider success never close an acceptance checkpoint. PR #1 stays draft.

Local native Codex integration checkpoint (2026-10-02):
- `python -m pytest agent_platform/tests -q`: 166 passed, 2 platform-specific skips, 1 Starlette/httpx warning; focused runtime/request/profile checks: 5 passed. SQLite migration/restart checks used real temporary files and runtime calls were fixtures/mocks.
- `npm.cmd ci --include=optional`: 26 packages, 0 vulnerabilities; React TypeScript/Vite build passed. Headless Chromium at 1440 px used an in-memory mocked API and verified the default request payload, visible disabled-runtime `WAITING_USER` feedback, idempotency header, no console/page errors and no overflow. No account refresh/provider/runtime call was made.
- Native Windows resolution was checked against installed `@openai/codex` 0.155.1 wrapper and matching vendored binary using an enabled settings fixture only; no executable was launched.
- Published commit: [4e054bf](https://github.com/jhinezeal123/kaggle_token/commit/4e054bf6a91e2d951b8acd246d6e595f3a414a3a). This is a local integration checkpoint, not full M4 acceptance.


## Local M5 offline backup/restore sub-checkpoint (2026-10-02)

This bounded local slice is accepted; the overall M5 checkpoint remains unchecked.

- [x] Offline backup snapshots real SQLite catalog and per-workspace databases plus a versioned manifest with SHA-256 file hashes. Backup requires the coordinator lock to be free and refuses pending/running account refreshes, jobs, active runs, or research requests with their IDs; it never cancels or stops work.
- [x] Restore requires a destination path that does not exist (even an existing empty directory is refused), validates exact manifest membership, file hashes, compatible SQLite schema/integrity/foreign keys, request diff path/hash, and contained managed paths before install.
- [x] The copied catalog drops sessions and oauth_flows using secure-delete and VACUUM; source catalog bytes and rows stay unchanged. Account snapshots remain metadata only. Request-owned source/, proposed.diff, and persisted reports are retained; transient scratch, credentials, cookies, environment files, and unrelated files are excluded.
- [x] Restore rebases only validated local run bundle references. Run/request/workspace/account identities, ambiguous submission states, external/remote references, and code/data/evaluation hashes are preserved. Temporary SQLite startup checks confirmed no run submission or provider inspection.
- [x] python -m pytest agent_platform/tests/test_backup.py -q: 3 passed, 1 skipped. python -m pytest agent_platform/tests -q: 169 passed, 3 skipped, 1 Starlette/httpx deprecation warning. git diff --check passed. CLI help and missing-data-dir JSON error smoke passed.
- [ ] Host-level symlink/junction test remains unverified: symlink creation was unavailable on the Windows host. Code rejects symlinks and Windows reparse points; this is not counted as test acceptance.

No provider/model call, account refresh, credential access, preview change, or external service operation was performed for this slice. Remaining M5 work includes private team access, Notion/W&B sync/history/conflict handling, and the rest of operator documentation.

## Local M5 Markdown export sub-checkpoint (2026-10-02)

This local-only sub-checkpoint is complete and verified. M5 overall remains unchecked.

- [x] `python -m agent_platform.apps.export_report --data-dir <coordinator> --workspace-id <ws-id> --destination <new-directory>` exports one selected workspace without starting Platform, scheduler, runtime, or providers. Logs are opt-in.
- [x] Catalog and workspace use separate query-only SQLite read transactions; the report states the export time and makes no cross-database atomicity claim. Output is `report.md` only in a new directory outside the data root.
- [x] Safe history/pin projections preserve recorded IDs/statuses, known attribution, Training metrics and ETC observations. Local evidence links appear only after containment and hash checks; evidence is not copied. Missing, unsafe, or mismatched paths are unverified. Sensitive text is redacted; auth tables are not exported.
- [x] Temporary SQLite tests cover two-workspace isolation, export while a coordinator lock is held, unchanged source auth/job/run/event rows, request stages/diff, verified/missing/traversal/hash-mismatch evidence, log escaping/redaction, and CLI help/success/error.
- `python -m pytest agent_platform/tests/test_markdown_export.py -q`: 3 passed in 1.34 seconds. `python -m pytest agent_platform/tests -q`: 172 passed, 3 skipped, 1 existing Starlette/httpx warning in 141.34 seconds. `git diff --check` passed; CLI help passed.
- Published checkpoint: [088cd44](https://github.com/jhinezeal123/kaggle_token/commit/088cd442b0dd6a4bd19c165def60b8aba561311f). This does not complete M5. No provider/model call, account refresh, external evidence copy, or preview update was performed.

## Local M5 owner health projection sub-checkpoint (2026-10-02)

The owner-scoped cached health projection and desktop panel are implemented and locally verified. M5 overall remains open. The combined health/log checkbox remains unchecked because redacted log history is still unimplemented.

- `GET /v1/workspaces/{workspace_id}/health` uses existing owner authorization before resolving the selected workspace database. Public `/health` and CLI status remain unchanged. Missing workspace storage returns 409 and is not recreated; an unavailable queue read does not report zero counts.
- Scheduler reports unknown, healthy, stale, degraded, or unavailable with bounded timestamps/counts/fixed failure categories. Job counts are selected-workspace only. Cached account health does not discover files or refresh accounts and maps unrecognized failure text to a safe fixed message.
- Settings shows loading/error/retry feedback, retains the last good current-workspace snapshot, and rejects late results after switching workspaces. Connections and Runs navigation remains usable.
- Focused `python -m pytest agent_platform/tests/test_health.py -q`: 4 passed, 1 existing Starlette TestClient/httpx warning. Full `python -m pytest agent_platform/tests -q`: 176 passed, 3 skipped, 1 existing Starlette TestClient/httpx warning in 176.97 seconds. Skips are not counted as passes.
- `npm.cmd ci --include=optional`: 26 packages installed, 0 vulnerabilities. `npm.cmd run build`: TypeScript and Vite 8.3.1 passed (191.65 kB JS / 20.65 kB CSS). `git diff --check` passed.
- Chromium mock desktop smoke at 1440 x 1000 delayed workspace A until after switching to B; B retained 22 pending while A's 99 never appeared. Retry feedback and last-good retention through a second mocked HTTP 503 passed, as did Connections and Experiments/Runs navigation. Viewport/document/body widths were all 1440; zero uncaught page errors. Two browser network-console errors were the expected mocked 503 responses; no unexpected console errors occurred. No real account, provider, model, or runtime calls were made.
- Published commit: [4cb6489](https://github.com/jhinezeal123/kaggle_token/commit/4cb6489932304461b5abc0cef5765a92370b5641).

## Local M5 W&B cached-reader backend sub-checkpoint (2026-10-02)

The reviewed local backend checkpoint is published at [5d1fcc7](https://github.com/jhinezeal123/kaggle_token/commit/5d1fcc7a4e36f957be1aa68944d77d65a66c86e0).

- [x] Owner-only immutable W&B run binding and explicit refresh; authorized workspace members read only the selected workspace cache. GET returns at most 500 history points, 1,000 summary values, and 100 artifact metadata rows with separate truncation flags; all cached SQLite rows remain intact, and local run state remains authoritative.
- [x] Optional wandb==0.30.0 child is disabled by default. Explicit reads use bounded sparse-history pages and metadata-only artifact reads; lease-fenced atomic updates retain last-good data on timeout, errors, and restart.
- [x] Local validation: python -m pytest agent_platform/tests -q — 185 passed, 4 skipped, 1 warning; isolated exact-pinned SDK fake-transport contract — 1 passed; python test_sessions.py and python test_proxy_pool.py passed; git diff --check passed.
- [x] Bounded live W&B private-project/run reader acceptance (details below).

Live read evidence, 2026-10-03 (Asia/Saigon): private entity jhinezeal123-uit project ailab-diagnostics (project ID UHJvamVjdDp2MTphaWxhYi1kaWFnbm9zdGljczpqaGluZXplYWwxMjMtdWl0; access read back PRIVATE), remote run localdiag20261003a1b2 (https://wandb.ai/jhinezeal123-uit/ailab-diagnostics/runs/localdiag20261003a1b2). Local ETC run run_30cd030bec434837b6c807169ea58b4a SUCCEEDED and processed pinned CSV inputs 1,2,3 into 2,4,6; report official_score=false; input/helper/output/report SHA-256 pins: 398691f9…edbb / eeec8870…dbdd / dd6679af…d3f7 / 65e53fd8…f8fe3. Product owner binding and refresh job 0133461be020400fba1b8358d1691db7 reached DONE, attempts=1; cached summary processed_value=6, history (0,2),(1,4),(2,6), artifact metadata size 236 bytes. Independent SDK lookup observed remote state finished and artifact files processed.csv/report.json (2 files); cache does not expose remote run state or file count. Three cache-only snapshot/history GETs followed TrackingService.snapshot/history_page and left last_attempt_at and job attempts unchanged, so no new refresh was observed; this is not an HTTP request counter or runtime request cap. SDK subprocess/retries remained bounded by the hard process deadline. Notion, team, research, Kaggle, broader sync/outage and M5 gates remain open.
- [x] Local GUI consumer and cached-history pagination have the verified local checkpoint below; live W&B reader acceptance is recorded above, and M5 overall remains unchecked.

## Local M5 W&B cached-reader GUI sub-checkpoint (2026-10-02)

The local owner-facing cached W&B run-detail panel and per-metric history pagination are published at [3a3818d](https://github.com/jhinezeal123/kaggle_token/commit/3a3818da56abf4d2aace5982fcae94ef9f7dc18e). The bounded live reader is documented above; broader remote sync/outage work and M5 overall remain open.

- [x] Workspace membership role is server-derived. Owners can bind an immutable remote run reference and explicitly queue refresh only when local reader readiness allows; members can read authorized cached data. Cached GETs never call W&B. History is browsed per metric with bounded older/newer pages; summary/artifact previews remain bounded. Remote continuation and local truncation are labeled separately; ETC observations are not presented as a score.
- [x] 401/403/404 clear inaccessible data. Same-selection transport/5xx failures show retry feedback while retaining the last valid snapshot/history page. Workspace/run/metric generation guards reject delayed responses from older selections.
- [x] Full platform validation after backend changes: `python -m pytest agent_platform/tests -q` — 186 passed, 4 skipped, 1 Starlette/httpx deprecation warning. Skips remain non-acceptance evidence; the optional pinned SDK contract separately passed in its isolated test environment as recorded above.
- [x] `npm.cmd ci` — 26 packages installed, 0 vulnerabilities. Final `npm.cmd run build` after the transport-retention fix — TypeScript and Vite 8.3.1 passed (206.95 kB JS / 23.57 kB CSS).
- [x] Temporary Playwright 1.59 Chromium smoke at 1440×1000 with all API calls intercepted and non-local destinations blocked. It covered owner/member, binding/readiness, refresh, cached page navigation, delayed workspace/metric responses, and access denial. After successful loads, intentionally aborted snapshot and history GETs retained valid summary/chart/page with visible retry; explicit retries recovered, while 403 still cleared unauthorized state. Three mocked 403 responses and three local `net::ERR_FAILED` messages were expected test stimuli; zero unexpected console errors, uncaught page errors, non-local attempts, or horizontal overflow. CUA had no browser surfaces, so the local headless Playwright/Chromium installation was used; no package was added.
- Bounded real W&B project/run reader acceptance is recorded above. Broader remote sync/outage work and M5 overall remain open.

### Local M4 research output contract checkpoint (2026-10-03)

Published [commit 0c5b4a8](https://github.com/jhinezeal123/kaggle_token/commit/0c5b4a83128e09ee359d71f49ef540aa4c31f001). Codex-native Coder output now uses a strict `files` array of `{path, content}` entries and normalizes it to the existing runtime byte map; the shared service/BYO contract remains unchanged. Planner and Analyst use typed schemas, and malformed outputs persist safe diagnostics.

- `python -m pytest agent_platform/tests/test_research.py -q`: 18 passed, 1 existing Starlette/httpx deprecation warning.
- `python -m pytest agent_platform/tests -q`: 189 passed, 4 skipped, 1 existing Starlette/httpx deprecation warning.
- Architecture test: 1 passed. `git diff --check`: passed.

This was local verification only; no live research job/model call was made for this checkpoint. Research live verification and overall M4 acceptance remain open.

### Local M4 required workload source checkpoint (2026-10-03)

Published [commit 1e110e2](https://github.com/jhinezeal123/kaggle_token/commit/1e110e24188a77f1560ad1cb8f9026393bf42cfb). Research coder proposals now require root `workload.py` with loader-compatible module-level `preflight(context)` and `run(context)` entrypoints, and permit only Python helpers under `source/`. Static syntax/signature checks do not import or execute proposed source. Missing/invalid required source and empty diffs persist as coded failures. Valid local propose-only fixtures retain the pinned expected outputs `output/processed.csv` and `output/report.json`; no measured run or score is inferred.

- `python -m pytest agent_platform/tests/test_research.py -q`: 21 passed after the final test-only expected-output fixture refinement.
- `python -m pytest agent_platform/tests -q`: 192 passed, 4 skipped, 1 existing warning; this full-suite run preceded only that test-only fixture refinement. Architecture check and `git diff --check` passed.
- This is local verification, not live research acceptance. M4 live verification and overall M4 remain open; no M4 checkbox is closed by this checkpoint.

### Local M4 research runner-contract repair checkpoint (2026-10-03)

Published [commit 694fea8](https://github.com/jhinezeal123/kaggle_token/commit/694fea8f83d71850df0ecb88a7ce443a3ff82f6d). This repair fixes exact UTF-8 diff persistence/hash calculation, reconciles request-stage lifecycle atomically, and gives Processing Coder the built-in runner's actual context/output/result contract. Proposal evidence now states static syntax/AST validation only, source not executed, runtime not verified.

- Prior live request `req_35fcd5dd73434837bfeab408d6969630` used three actual Planner/Coder/Analyst CLI calls (eight actual calls cumulative) and returned `SUCCEEDED`, but failed M4 acceptance. Stored `proposed.diff` SHA-256 was `d878cc0c9c5f4a641f59c5b2bf9e03fbad4ac4b63e2f69ff6fac8404c9041cbe`; report `diff_sha256` was `c634ed6c39cc0195b7d650f42b88630f4508491b27f054c64e71b0b45f8b601e`. The generated source wrote below a second `output/` directory and returned absolute strings instead of the runner's artifact objects. An `agent` stage remained `RUNNING` after the request was terminal. Proposed code was not executed; metrics/score were not accepted and the pinned run list stayed unchanged.
- `python -m pytest agent_platform/tests/test_research.py agent_platform/tests/test_markdown_export.py agent_platform/tests/test_workbench.py::test_etc_subtypes_emit_distinct_pinned_output_contracts -q`: 28 passed, 1 existing Starlette/httpx warning.
- `python -m pytest agent_platform/tests/test_architecture.py -q`: 1 passed. `python -m pytest agent_platform/tests -q`: 192 passed, 4 skipped, 1 existing warning in 163.86s. Skipped infrastructure coverage remains non-acceptance evidence.
- M4 live acceptance and overall M4 remain open. This checkpoint does not close either checkbox.

## M5 run-only Notion mirror checkpoint (2026-10-03)

Published checkpoint: [3db6c9f](https://github.com/jhinezeal123/kaggle_token/commit/3db6c9f605096b524ff1d86587152b8de89751f3). This is a local run-only backend and scoped CLI checkpoint: schema v9 adds workspace-scoped durable mirror state, owner-only binding defaults OFF, and durable sync jobs mirror platform-owned run fields. User-owned Notion notes, comments, and other properties are preserved. Create intent, attempt/binding/snapshot fencing, aggregate deadline handling, and verified readback are covered by local fixtures.

Bounds: Notion-Version `2026-03-11`; parent-child discovery requests up to 3 pages of 100 children, with at most 10 candidate detail reads. Discovery is complete only with valid pagination metadata and explicit `has_more=false`; malformed or capped/incomplete discovery fails closed. Run lookup reads one page of 10 and fails closed on malformed or additional-page results. Collection initialization is capped at 15 HTTP requests; a sync batch is capped at 15 requests (3 runs × at most 5 requests each). Each HTTP operation has a 3-second timeout; the aggregate monotonic job budget is `min(50 seconds, remaining 60-second lease minus 10 seconds for finalization)`. Streamed decoded response bodies are capped at 1 MiB.

Validation: `python -m pytest agent_platform/tests -q` — **212 passed, 4 skipped, 1 existing Starlette/httpx deprecation warning, 171.80s**. Focused Notion/SQLite/architecture checks: **40 passed, 1 warning, 26.98s**. Temporary SQLite files and sanitized HTTP fixtures were used; this checkpoint does not prove live Notion write/readback capability.

M5 overall remains open. Live Notion create/update/readback and grant verification, comments/notes and conflict handling, author mapping, delta-log work, and operator documentation remain open. This checkpoint does not close those gates.

### Notion dispatch repair checkpoint (2026-10-03)

- Published repair: `b7f23d0ec5f516fd2904fef9b7f835ca9bd23eb2`. `Platform._process_notion_job` now obtains the optional deadline scope from the transport already owned by `runtime.notion`; the regression runs the real platform dispatcher with a claimed SQLite initialize job and verifies scope entry/exit, job settlement, and READY state.
- Validation: `python -m pytest agent_platform/tests -q` — **213 passed, 4 skipped, 1 existing warning in 215.22 s**. The Notion module — **20 passed, 1 warning in 15.46 s**. The four skips are not counted as passes.
- Published Notion bounds remain: each HTTP operation times out after 3 seconds; each job uses `min(50 seconds, remaining 60-second lease minus 10 seconds finalization margin)` and caps decoded response bodies at 1 MiB. Collection initialization allows at most 15 transport attempts; each sync batch allows at most 15 for up to 3 runs. The live acceptance harness has a 50-attempt total cap.
- Live Notion create/readback remains unverified and open. The authorized attempt sent **0 provider requests** and created no remote object; production dispatch failed before entering the service and was repaired here. The same isolated initialize job has not been reclaimed. M5 overall, live write/readback, notes/comments and delta-log work remain open.


## Live Notion run-mirror acceptance checkpoint (2026-10-03)

Published source: [b7f23d0](https://github.com/jhinezeal123/kaggle_token/commit/b7f23d0ec5f516fd2904fef9b7f835ca9bd23eb2). The repaired production path initialized one owner-scoped collection and mirrored one existing ETC SUCCEEDED run: [collection](https://app.notion.com/p/eb6d47971106417cae8518ee932f63f1) and [run page](https://app.notion.com/p/Local-processing-diagnostic-3ee281b55ea081cd9216e80ae5601e5f).

The bounded acceptance instrumented 7 production adapter request attempts, not an independent network count: initialize job job_97749d0fb86a4213bb4ac77dd251a39d attempt 2 made 3 successful requests; sync job job_1080fbd3017c446f9ee73089d961534c attempt 1 made 3; repeat-sync job job_3517f97051fc4a4a85eefbae3b6355d5 attempt 1 made 1. Exactly one database and one run page were created; repeated sync read the same page without a duplicate. Discovery read all 12 parent children in one 100-item page (has_more=false); run-marker query completed with no match before creation.

Both page readbacks matched the normalized platform-owned snapshot. Persisted ETA seconds=0 was mirrored as stored; the run has no official competition score. SQLite desired/acknowledged run version 4 and hash 1e1863d8e216721298c0920ac92827fd81f1c6352d68e579ce09eaf941e315f agree; sync requested/acknowledged version 2 agrees. The final cursor is cleared after the completed full sweep. Cached status GETs and scoped CLI status added zero adapter calls. Original catalog/workspace databases and source artifacts remained unchanged, and secret-absence assertions passed for SQLite, intent/result, API, and CLI output.

This verifies the bounded run-only collection/write/readback/idempotency gate. Notes/comments/body integration, author/conflict behavior, delta-log batching, applicable data-source/comment grant verification, and M5 overall remain open. No private receipt path or credential is included.

### Bounded native propose-only Processing research acceptance (2026-10-03)

- Against published source `47d1fcdc80a9ae17ba34ac91b67a69b8db9ae1b2`, request `req_025bb0f91ed8450eb0246c6c2d341789` completed `SUCCEEDED` in 117.36 seconds with all 14 stages successful. It used three actual Codex CLI launches (`gpt-6-luna`, MAX; Planner, Coder, Analyst), for 11 cumulative launches including the historical eight.
- The nonempty persisted diff SHA-256 `9d0ed3f42cd40199214854c0d684124f0667946d728f6f7da68c9f760f48eac8` matched the report. Static inspection found `preflight(context)` / `run(context)`, output rooted at `context["output_dir"]`, and relative dataset/summary/report artifacts. The pinned measured baseline remains 2, 4, 6; proposed cumulative values 2, 6, 12 were not executed. No source ran and no new run was created.
- Report comparability is `UNVERIFIED`; source execution/runtime verification and metrics availability are false, with no measured run ID or metrics. `official_score=false` is in the request data specification, not a report field; the report has no `official_score` or `evaluation` field.
- A separate read-only Notion comments-list probe returned HTTP 200, zero unresolved comments, and `has_more=false`. This proves list-read capability only, not comment insertion or teammate access. M4/M5 overall, measured execution, and broader Notion data-source/notes/comments/log grants and sync remain open.

Documentation: [commit c6fe5df](https://github.com/jhinezeal123/kaggle_token/commit/c6fe5df45e0607125dcb6002beabd51266385e3b).

## Local owner-approved Processing proposal execution checkpoint (2026-10-03)

- [x] Processing-only request validates outputs without inventing a score.
- Published at [e2543eb](https://github.com/jhinezeal123/kaggle_token/commit/e2543eb48689d61a7e5533e5fae5039e9a83f409). The owner-approved API action is `POST /v1/workspaces/{workspace_id}/requests/{request_id}/run` with confirmation and an idempotency key; the project-scoped CLI invocation is documented in [IMPLEMENTATION_PLAN.md](https://github.com/jhinezeal123/kaggle_token/blob/main/agent_platform/docs/IMPLEMENTATION_PLAN.md). The acceptance run used the owner API; the CLI contract is covered by platform tests. Proposal execution is explicit, not automatic.
- One API POST and one real LocalNotebookEnv submit produced `run_c0261d1cc3bf419fa3ff332fb702df34` with status `SUCCEEDED`; the durable job completed `DONE` on attempt 1. The pinned three-row Processing output was `(1,2,2), (2,4,6), (3,6,12)` for value, doubled, and cumulative processed value. Preflight passed; payload rows=3 and `synthetic=false`; measurements are empty and `official_score=false`. The actual run report records source execution/runtime verification, no measured metric, and `comparability=UNVERIFIED`; the original proposal remains propose-only and unchanged.
- Raw CSV bytes, the composite manifest input identity, approved source and diff were checked according to their separate pin definitions. Original catalog, workspace database, and artifact-tree fingerprints matched before and after. No source was executed outside the one bounded local run, no extra model/CLI launch occurred, and cumulative actual Codex CLI launches remain 11.
- Validation: `python -m pytest agent_platform/tests -q -rs` — **222 passed, 4 skipped, 1 warning in 424.11 seconds**; `python test_sessions.py` — **30 PASS**; `python test_proxy_pool.py` — **PASS**; `git diff --check` — **PASS**. An earlier full run had 221 passed, 4 skipped, and 1 failure in the timing-based expired-submit boundary test; the cause was not established. The later deterministic SQLite-lease boundary test and final suite passed.
- M4 overall, a real Training ablation, a second actual agent CLI, team-device access, broader Notion notes/comments/log sync, and M5 overall remain open. See the implementation plan for output hashes and detailed local acceptance evidence.


## Local M3 SDK client-boundary and owner account-root software checkpoint (2026-10-03)

Software slice published at [f3fd7e9](https://github.com/jhinezeal123/kaggle_token/commit/f3fd7e9767430d81a3599b187da4e3322a7a1e84). This completes no M3 live checkpoint.

- `KaggleSdkAccountClient` no longer imports or initializes the vendor SDK for an ordinary (non-direct) client. Every operation already routes to the spawned request child, so the parent now only validates its arguments and holds no vendor objects; the vendor client and session are created only on the direct path (the spawned child, or an injected offline test seam). This removes a concurrent first-import race between coordinator threads, which CPython aborts as an import deadlock before any request is sent.
- `AGENT_KAGGLE_ACCOUNT_ROOT` separates the owner account root (`accounts.json` plus credential files) from the project source/bundle root. Unset it defaults to the project root, preserving the previous resolution; `Platform` resolves it once and shares that root with the launch gate and the local account inventory. A configured root that is not an existing directory fails closed in the credential/account-metadata lookup used by gate readiness, identity verification and owner account actions, while the bare policy read stays fail-soft. `agent_platform/apps/api/main.py` needed no change.
- New coverage: a cold-interpreter regression asserts that concurrent construction and close of ordinary clients makes no vendor import attempt (import audit), loads no vendor module and opens no socket; another asserts one exact routed child call with exact arguments and timeouts and that a closed client cannot route again; the transport test asserts the owning `trust_env=False` session on the direct path. Account-root tests cover inventory/gate/CLI consistency, default compatibility and source/policy separation, and that no token or path appears in an HTTP payload.
- Validation: `python -m pytest agent_platform/tests -q` — **231 passed, 4 skipped, 1 warning in 272.58 seconds**; focused `test_accounts.py` — 52 passed, 1 skipped; `test_m3_acceptance.py` + `test_architecture.py` — 4 passed; `python test_sessions.py` — **OK (0 fail)**; `python test_proxy_pool.py` — **PASS**; `git diff --check` — exit 0. The four skips are unchanged environment skips: optional W&B SDK contract test (not installed), POSIX process-group containment (covered on Windows by Job Objects), and two Windows symlink-privilege fixtures.
- Frozen live diagnostic (evidence, not acceptance): the one authorized isolated attempt `run_f13357ad531b41348e057be24d3b1fb0` (idempotency key `m3-cancel-iyppxm-20261003-01`) ended `SUBMISSION_UNCERTAIN` with `Provider launch outcome is ambiguous: deadlock detected by _ModuleLock('kagglesdk.kernels.services.kernels_api_service')` — the defect fixed above. The failure occurred inside `submit()` before its vendor client construction returned, upstream of `identity()`, `authorize()` and `save_kernel`, so this intent performed **zero upstream mutations** (code-path evidence, not a network capture); the submission job is quarantined (`state=failed`, `retry=False`) and no reservation was written. It produced no terminal `CANCELLED`, no stopped checkpoint and no remote logs; a read-only kernel lookup returned HTTP 403, which is inconclusive and is not treated as proof of absence. The run stays `SUBMISSION_UNCERTAIN`, was not forced terminal, and no cancel was sent.
- Counters stay separate and unchanged: the historical isolated Kaggle smoke policy remains `max_runs=1`, `used_runs=1`, `remaining_runs=0` (read-only; it is not the product launch history); the isolated cancel policy for this diagnostic is `max_runs=1`, `used_runs=0`, `remaining_runs=1` with no reservation written, and the frozen intent may not be re-POSTed; cumulative actual Codex CLI launches remain 11.
- Overall checkpoints unchanged: the M3 checkpoint above stays unchecked — live cancellation terminal proof, live stopped-checkpoint collection, full live-notebook log parity and measured provider latency/recovery remain open — and M4 overall and M5 overall remain unchecked. Nothing here is promoted from fixtures.

## Local M5 Notion run-mirror GUI sub-checkpoint (2026-10-03)

- [x] Cached Notion run-mirror GUI: member read/owner actions/workspace Sync, versions/states/links verified.

Published GUI slice at [dc1bace](https://github.com/jhinezeal123/kaggle_token/commit/dc1baced1f018daa81f9dc3962bf5abd280e7f58), with the operator note in [NOTION_RUN_MIRROR.md](https://github.com/jhinezeal123/kaggle_token/blob/main/agent_platform/docs/NOTION_RUN_MIRROR.md) and the dated evidence in [IMPLEMENTATION_PLAN.md](https://github.com/jhinezeal123/kaggle_token/blob/main/agent_platform/docs/IMPLEMENTATION_PLAN.md). The run inspector reads one member-scoped cached endpoint (`GET /v1/workspaces/{id}/runs/{id}/notion`) that returns only already-persisted columns and builds no transport, re-reads no credentials, runs no discovery and writes nothing; a run that does not belong to the workspace is a 404. Members and viewers get cached state and zero write controls, while binding, initialize, sync and the uncertain-create confirmation stay owner-only on the server rather than merely hidden. The owner action is labelled **Sync workspace runs** because it queues a whole-workspace `notion.runs.sync` job, and the panel states that scope. The panel shows the current local revision beside the acknowledged revision, so a page that trails its run is not presented as current; a failed or in-flight sync normally leaves desired ahead of acknowledged, so revision dirtiness is now reported separately and can no longer mask a stored `ERROR`, `WAITING_USER` or `RUNNING` outcome. OFF, error, uncertain and stale-binding states are stated honestly, including that a page mirrored while a binding was enabled may still exist in Notion; links render only from a validated UUID handle and only for `https:` on `notion.so`/`notion.com`.

- Evidence: focused `test_notion_mirror.py` — **26 passed**, including four cases that drive real service paths on temporary SQLite (a real `fail_run` readback mismatch, a real duplicate-run-page `WAITING_USER`, a real claimed job parked at `CREATE_INTENT`) plus the cached member read route with a stale acknowledgement, each also asserting no vendor call during the read; reverting only the precedence fix fails all four. Desktop 1440 QA — **PASS, exit 0** across eight named states with no page errors, no horizontal overflow and every non-loopback request blocked. React build passed TypeScript and Vite (**218.45 kB JS / 25.96 kB CSS**).

- Combined-tree integration: the slice was committed as its own eleven-path commit and rebased onto published main `f3fd7e9767430d81a3599b187da4e3322a7a1e84` with no conflicts; all eleven blobs are byte-identical before and after, so the build and QA above were not re-run. The first combined full-suite run at `cd58c1d` gave **236 passed, 4 skipped, 1 failed**: `test_accounts.py::test_kaggle_sdk_hard_deadline_interrupts_slow_headers_and_body` exceeded a 4-second whole-operation deadline on the fast positive control and passed in isolation; that is an inference about scheduling pressure, not a proven cause. M3's fixture-only fix (`tests/test_accounts.py`, +4/-1, no production change; the positive control now uses the 20-second production cap) was cherry-picked as `9004ace`, and the final combined run at that revision gave **237 passed, 4 skipped, 1 warning, exit 0**. The four skips are unchanged environment skips and are not acceptance evidence.

- Fixture versus live: everything in this sub-checkpoint is local-only — temporary SQLite files, sanitized fake HTTP fixtures and a headless desktop browser with all non-loopback requests blocked. It proves the GUI read/authorization/state contract and does not prove live Notion create, update, comment or teammate capability; the separate live run-only collection/write/readback evidence above is unchanged by this slice. M3 live cancellation terminal proof, live stopped-checkpoint collection and measured provider log parity/latency, and M4 overall, M5 overall, team-device access, Notion comment writes and the wider Notion delta logs remain unchecked.

## Local M3 pinned-SDK guard and bounded Save provenance checkpoint (2026-10-03)

- [x] The Kaggle SDK boundary requires the pinned `kagglesdk==0.1.37` before any real vendor import, upstream request or launch-policy reservation, and both known kernel-Save failure branches now carry only bounded, allowlisted provenance (category `save_request_rejected` / `save_response_unverified`, fixed `save_kernel` stage, allowlisted field names) with no retry and no forced terminal outcome; local validation `python -m pytest agent_platform/tests -q -rs` — **241 passed, 4 skipped, 1 warning, exit 0**, and after the test-only child-spawn guard the focused `test_accounts.py` — **56 passed, 1 skipped, exit 0**; the four skips stay environment skips and are not acceptance evidence.

Published at [4616023](https://github.com/jhinezeal123/kaggle_token/commit/4616023dea7d9caee17dcee5cb72bff6a4610e9c) with the dated evidence in [IMPLEMENTATION_PLAN.md](https://github.com/jhinezeal123/kaggle_token/blob/4616023dea7d9caee17dcee5cb72bff6a4610e9c/agent_platform/docs/IMPLEMENTATION_PLAN.md); this software checkpoint completes no M3 live checkpoint. The global interpreter's `kagglesdk` 0.1.30 / pytest 9 mismatch stays a recorded environment risk that is **not** proven to be the cause of the ambiguous live Save; both frozen intent keys stay `SUBMISSION_UNCERTAIN`, the frozen budget stays `max_runs=1`, `used_runs=1`, `remaining_runs=0`, no further Save or cancel was sent, cumulative actual Codex CLI launches remain 11, and M3 overall (live cancellation terminal proof, live stopped-checkpoint collection, full live-notebook log parity and measured provider latency/recovery), M4 overall and M5 overall remain unchecked.
- [x] **Independent CP1 storage slice — 2026-10-03.** Durable workspace-account grant storage is committed as a narrow four-method `WorkspaceAccountGrants` port plus a short-transaction SQLite adapter over catalog schema 4: one additive `workspace_account_grants` table that is **empty by default** because no migration, membership change or workspace creation writes a grant, holding only the latest permission state per workspace and canonical account reference (not a full audit trail, and no credentials, budgets, notebook refs or raw provider errors). Released v3 archives stay usable: backup verification and Markdown export are read-only over source and archive bytes, and a v3 restore migrates **only the staged copy** to 4 before the existing integrity/scrub/inventory/path checks and the atomic publication, so it yields an empty grant table while a current v4 archive preserves recorded grants. Evidence: full platform suite on the final content **284 passed, 4 skipped, exit 0** (`-q -rs`, 245.09 s, isolated project venv), plus focused **126 passed, 2 skipped, exit 0**; committed checkpoint in [IMPLEMENTATION_PLAN.md](https://github.com/jhinezeal123/kaggle_token/blob/ce5c1f087959c4b1a9d64a03559c4d92c9fd769c/agent_platform/docs/IMPLEMENTATION_PLAN.md) and commit [`ce5c1f0`](https://github.com/jhinezeal123/kaggle_token/commit/ce5c1f087959c4b1a9d64a03559c4d92c9fd769c). **CP2 grant enforcement in the API, CLI, UI and job/run path is NOT implemented**, so full workspace account grants are not done and overall M3 and M5 stay open; live cancellation, stopped-checkpoint collection, live notebook log parity and measured provider latency remain OPEN. No zero-budget change, no new provider or native CLI call, and no claim of full team access.


---

## Completed checkpoint - local Tailscale shared-identity slice (server side, offline evidence)

- **Commit:** `860b1b6d97aa198e2460f92ecd8c9cbd296b3153` on `main` (parent `ce5c1f087959c4b1a9d64a03559c4d92c9fd769c`); 10 paths, +1475/-21.
- **Verified offline:** fail-closed Tailscale Serve identity (actor `tailscale:<login>` from exactly one verified `Tailscale-User-Login` header, no local-owner fallback), real-socket loopback gate with `proxy_headers=False`, strict `Host` audience and write-`Origin` check, canonical public origin with the default HTTPS port omitted, coordinator owner kept separate from workspace role, coordinator-managed spaces, additive offline owner association.
- **Temporary owner-only resource guards:** in shared mode every path that spends a globally configured private resource (run launch and resume for local and Kaggle, proposal approval, local agent CLI selection, workspace config and executable-code selection, Notion and W&B setup, global account administration) stays coordinator-owner only until per-workspace grants are wired; members keep ideas, notes, comments, scoped reads and cancelling their own runs.
- **Evidence:** full platform suite `311 passed, 4 skipped, 1 warning` (skips are not passes); focused shared-identity module `27 passed`; the whole `test_workbench.py` module `71 passed, 1 skipped`. An earlier worker job hung for about 31 minutes with no log or traceback and is **not** a pass; the hang did not reproduce at module scope and its cause is unexplained.
- **Docs:** operator contract [agent_platform/docs/TAILSCALE_ACCESS.md](https://github.com/jhinezeal123/kaggle_token/blob/main/agent_platform/docs/TAILSCALE_ACCESS.md) and checkpoint in [agent_platform/docs/IMPLEMENTATION_PLAN.md](https://github.com/jhinezeal123/kaggle_token/blob/main/agent_platform/docs/IMPLEMENTATION_PLAN.md).
- **Still open (manual, not enabled here):** Serve is **OFF**; no ACL, Funnel, invite or SSH change; live Tailscale identity, real two-device access and CLI parity unverified; **G5** (owner-only OS isolation before running member code) open; no live provider or model call, no submission and no credential use.
- **Not claimed:** workspace account and connector grants are **storage only** (catalog schema 4) - no grant API, no enforcement and no GUI wiring, so scoped account launch is not enforced. The overall M3 and M5 checkboxes stay unchecked.
---

## N1 CORE local completion

Commit `845a22cfa97ab94f533a99b4281e8cc7fd68e938` on `main` (parent `860b1b6d97aa198e2460f92ecd8c9cbd296b3153`, fast-forward).
Full platform suite on this exact source: 394 passed, 4 skipped, 1 warning in 334.88 s, exit 0. An earlier identical run on the same source reported 393 passed, 1 failed, 4 skipped in 368.35 s; that failure was a timing-sensitive workbench test outside N1 paths (child.pid not yet written when the recorded one-second limit fired) and it passes alone (1 passed, exit 0). The 4 skips are the unchanged baseline skips and count as unpassed..

Delivered in N1-owned paths only: `agent_platform/application/notion_logs.py`,
`agent_platform/ports/notion_logs.py`, `agent_platform/infrastructure/persistence/notion_logs.py`,
`agent_platform/infrastructure/notion_transport.py`, `agent_platform/infrastructure/persistence/schema.py`,
`agent_platform/infrastructure/persistence/backup.py`,
`agent_platform/infrastructure/persistence/markdown_export.py`,
`agent_platform/tests/test_notion_logs.py` (64 tests),
`agent_platform/tests/test_workspace_backup_compat.py` (19 tests),
`agent_platform/tests/test_backup.py`, `agent_platform/tests/test_sqlite.py`,
`agent_platform/docs/NOTION_DELTA_LOGS.md`, plus the acceptance section appended to
`agent_platform/docs/IMPLEMENTATION_PLAN.md`.

CORE behaviour: one collapsed toggle per mirrored run page, adopted once; the delta is redacted
before anything is hashed or sent; the redacted batch, its marker, range and SHA-256 are durably
pinned and authoritative afterwards; every created block is read back by exact block ID; the fence
is re-proved before every provider call and on every durable transition; recovery is serialized and
never resets a dispatched phase; raw local log rows are never rewritten. Workspace schema 9 -> 10 is
an additive staged copy and the catalog version stays 4, so a v9 archive still reads, exports and
restores.

Focused evidence already verified by the root on the same source: 83 passed (64 N1 + 19
compatibility, exit 0, 36.66 s), earlier final fence/recovery round 51 passed plus 1 pre-existing
warning (exit 0) and 82 passed plus 1 pre-existing Windows-symlink skip that stays unpassed (exit 0).

Strict bounds: 2 read pages per child scan; 16 service calls per attempt (at most 32 HTTP requests,
each bounded by the production 50 s job deadline with a 10 s finalization margin); 50 records or
16 000 characters per batch; 2 000 UTF-16 units per block; 8 blocks per batch. A partial or
unverifiable scan parks WAITING_USER for a manual decision.

NOT WIRED, and therefore not claimed: no API route, no CLI command, no GUI, and no lane auto-queues
the job. The macro items M3, M4 and M5 and the overall Notion log-mirror feature checkbox stay
unchecked. No real Notion insert, no collapsed-toggle rendering and no 429/529 Retry-After behaviour
were exercised; a toggle longer than the bounded two pages cannot be reconciled automatically.

Gates unchanged by this work: no Tailscale Serve or two-device proof; cpu Save UNCERTAIN, max 1,
used 1, remaining 0; native CLI calls 11, remaining 0.

Incident record: the protected previews on ports 8781 and 8799 were stopped by an older CP2 worker's
global kill command, with no per-PID causal receipt. The root verified both are absent; N1 performed
no cleanup and no restoration.

---

## CP2 - workspace account access: accepted for this checkpoint (2026-10-03)

- Backend: catalog schema 4 workspace grant rows, a role-derived capability set per workspace, and
  grant/revoke scoped to (owner, workspace_id, account_ref).
- Desktop GUI: 8 scenarios, 315 checks, 0 failed (api 74, owner 34, member 37, viewer 37, wsowner 24,
  ts401 16, switch 35, mutation 58); production build exit 0.
- Combined suite through the guarded helper (Python 3.12.3 / pytest 8.4.2, `agent_platform/tests
  -q -rs`): 437 passed, 4 skipped, 1 warning in 434.59s; the pytest return-code file reads exactly 0.
- Evidence limitation: the OS exit code of that pytest child is UNAVAILABLE - the detached wrapper's
  timeout path ended before it appended its receipt line. The child was observed absent afterwards
  and no worker killed it; the empty faulthandler dump is not treated as proof of clean teardown
  because the watchdog is cancelled when pytest returns.
- Run history (not acceptance): an unguarded helper re-ran pytest inside Windows spawn children (a
  harness defect diagnosed by the root, fixed by keeping all work in main() behind `__main__`); one
  guarded run was interrupted with unknown outcome. The tracking restart test was repaired to own the
  queue and to always close the app; production queue, scheduler and reader were not modified.
- Open gates: no real Tailscale two-device proof, the live Kaggle checkpoint remains cancelled, and
  macro milestones M3/M4/M5 are unchecked.

### Wording correction (2026-10-03)

The earlier sentence "the live Kaggle checkpoint remains cancelled" was ambiguous and could imply a
terminal confirmation that does not exist. Corrected statement: **live Kaggle cancellation and
checkpoint acceptance remain OPEN**. Both frozen run attempts stay **SUBMISSION_UNCERTAIN** - no
provider operation, cancellation, status query or reconciliation was performed, and none is
permitted. There is no terminal checkpoint proof, and the native run budget stands at max_runs=1,
used=1, remaining=0.

### CP2 dashboard connection-state follow-up (2026-10-03)

- [x] Healthy empty bootstrap: once the identity read and the workspace-list read both succeed, the
  desktop shell reports a healthy connection even with zero workspaces, and the recovered bootstrap
  error is cleared. The owner keeps the create form; member and viewer keep the existing no-create
  prompt, and no workspace or account row is invented.
- [x] Global Refresh has immediate pending feedback and an independent single flight: pending is set
  on click, the button is disabled with `aria-busy`, the shell reads "Refreshing..." / "Checking
  connection..." instead of a false Offline, duplicate dispatches coalesce, and workspace selection
  is never blocked.
- [x] The selected workspace is read after the awaits, so a workspace selected while the list was in
  flight stays selected.
- [x] Failure paths stay visible and fail closed: 503 and 401 on the identity read and 403 on the
  workspace list are reported, capabilities fall closed with no invented owner fallback, and one
  explicit Refresh recovers the shell.

Evidence (browser automation against a real temporary API with temporary SQLite catalogs and fake
inventory; no provider, credential, agent CLI or session operation): source commit `0b5f5e3`
"Report a healthy connection for an empty workspace list during global refresh" - +27/-8 in
`agent_platform/frontend/src/App.tsx` plus the new
`agent_platform/tests/desktop_qa_connection_state.py`. Production `tsc` + vite build passed
(`npm.cmd run build -- --outDir <isolated temp outDir> --emptyOutDir`, exit 0); the focused runner
`python agent_platform/tests/desktop_qa_connection_state.py --shots <temp> --dist <temp>` recorded
nine browser scenarios, 304 named checks, zero failures in 114.0 s, including the earlier scoped
switch and mutation scenarios re-run against the same isolated build. A copy of the pre-fix bundle
reproduces the empty-list bug, so the new checks are not vacuous.

Limits: the automatic full backend suite was not rerun for this App-only change, and the earlier
437 passed / 4 skipped evidence belongs to its own recorded backend source. Direct duplicate
invocation of the internal singleflight callback was not DOM-proven; the disabled-button and
no-duplicate-network behavior was proven. The bundle the local preview served was not replaced
during testing, because the app resolves its frontend directory from `__file__` and exposes no
settings seam.

Unchanged by this follow-up: scoped account access, catalog schema, grant storage, backup/export,
the seven MCP tools, and every checkbox recorded above. Still open, with no change to the earlier
statements: no live provider, CLI-agent or multi-device Tailscale proof, and live Kaggle
cancellation/checkpoint acceptance remains OPEN with both frozen run attempts SUBMISSION_UNCERTAIN
and the native run budget at max_runs=1, used=1, remaining=0. Macro milestones M3, M4 and M5 remain
unchecked.


### N2 software checkpoint - bounded Notion log-delta queue (2026-10-03)

Published on `main` as `89d41ed1a2ab74b496cade461ceebb5de3b55ccd` (base `0bca07156edee64f06ad3d8946f83773b65b1c94`; commits: N2 core `96dce51`, app lane + scoped API/CLI + desktop panel `f06db08`, full-app integration QA `ff3dd78`, QA gap fix `fa805c1`, evidence append `a41e54c`, whitespace trim `50d9f36`, plan checkpoint `89d41ed`).

- [x] Bounded automatic log-delta producer on the single existing fair Notion lane. No new lane, service, table, column, index or migration: workspace schema stays at version 10, and catalog, backup/export and the frozen N1 core files are untouched.
- [x] Cached scoped status plus `logs-sync` and `logs-confirm-absent` through the real API and the scoped CLI.
- [x] Collapsed scoped desktop panel nested inside the existing run-mirror panel, with immediate action feedback and guarded polling (3 s active, 10 s idle, paused while hidden, at most one GET in flight per scope, every response fenced by a WS+RUN scope and a generation).
- [x] Accepted N1 behaviour preserved: redaction of mirrored deltas, durable pending pins, readback of the acknowledged cursor, and the explicit uncertainty recovery that needs a checked box plus a bounded reason.
- [x] Combined backend suite, run once on the frozen source: `python -m pytest agent_platform/tests -q -rf -p no:cacheprovider` -> 516 passed, 4 skipped, 1 warning in 382.13 s, real OS exit 0 (recovered through kernel handles because PowerShell 5.1 `Start-Process -PassThru` returns an empty `.ExitCode`). The same four skips stay unpassed and are named in the plan checkpoint.
- [x] Legacy mock self-checks: `python test_sessions.py` -> OK (0 fail) and `python test_proxy_pool.py` -> PASS; both real OS exit 0; neither used `--live`, so no provider traffic.
- [x] Combined React build: `npm run build` -> exit 0 (`dist/assets/index-BIjFOm34.js` sha256 `24703b06b4bc3b8de983ebb399ffb6a3c88aa4388a6ec001fa5e84fbfee0cca3`, CSS bundle unchanged at `9ac0c8546ce9174d5fe9a5c0f13aabf6b833dfba230e86e7fdd772523e0de8f4`).
- [x] Full-app headless smoke, run once on that build: 94 checks (owner 30 / roles 45 / switch 19), 0 failed, OS exit 0, 52.51 s. It serves the built frontend from the real app on loopback over a real temporary SQLite catalog and real per-workspace SQLite files with the vendor adapter offline (0 calls) and the coordinator loop never started.
- [x] Composition proven from the live DOM: the log section is nested inside the run-mirror panel and nowhere else (one mirror panel, one log panel, one in the document), collapsed by default; the owner write reaches the real route with 202 and leaves exactly one durable `notion.logs.sync` job for that run; a member, a viewer and a workspace owner without the integration capability each read cached state with no write control and are refused 403 by a direct POST with and without the configured Origin, leaving the job table and both cached rows unchanged; switching run and workspace moves the panel with the selection.
- [x] The 32 isolated component/race checks from the earlier panel run were not repeated because the panel blob is unchanged.
- [ ] Live Notion log-delta round trip: not performed and not claimed - the provider adapter is an offline fixture and no Notion or Kaggle traffic occurred.
- [ ] Two-device Tailscale proof and narrow/mobile layout: still open; the second-device gate remains deferred by the owner, and identity is exercised through the injected header in fixture-based tests only.
- [ ] Inbound Notion comments/Notes handling and general training-proposal completion: not claimed.
- [ ] Macro milestones M3, M4 and M5 and the frozen live-Kaggle cancellation/checkpoint gates: unchanged and open. The native run budget stands at max_runs=1, used=1, remaining=0.

Software-only checkpoint: the local preview at 8781 was not changed (its backend predates these routes and a frontend-only swap would be incoherent), the frozen services, databases and assets were not touched, no credential was read and no vendor API was called.

### Training proposal execution - software checkpoint (2026-10-04)

- [x] Owner-approved TRAINING proposals run end to end on the existing `training.linear_synthetic` recipe with the pinned synthetic inputs; the protected template, preflight, registered finite metric and provenance are required, with no new recipe, provider or dependency.
- [x] Training contract fields (schema, version, metric, dataset, split, scope, direction, synthetic data policy, bounded seed) are validated before any run or job exists; another notebook type is refused.
- [x] Every declared checkpoint record is verified structurally before success and again at collection - canonical state hash, exact code/data/evaluation/compatibility pins, pinned runtime, bounded step - so a forged record cannot hide behind a later valid one.
- [x] Full platform suite on the rebased source: 555 passed, 4 skipped, 1 warning, 414.97 s, OS exit code 0; the 4 environment-gated skips remain unpassed.
- [x] Regression falsifications kept: missing `state`, forged pins, runtime mismatch and malformed-first/valid-last all reached `SUCCEEDED` before and now fail with no `result.json`.
- [ ] Proposal-sourced checkpoint resume stays deferred; direct declared-workload resume is intact.
- [ ] Real competition-data training, dependency installation, remote/generated execution and real native agent/CLI Training proof: not performed or claimed; no score or model-correctness claim.

Detail: [Training doc](https://github.com/jhinezeal123/kaggle_token/blob/main/agent_platform/docs/TRAINING_PROPOSAL_EXECUTION.md)

### N2 live Notion log-delta: limited functional evidence (PARTIAL, 89d41ed1/tree b97b7e46)

- [x] Real local CPU run run_fa8256cc5b66410eaac735f570293f81 reached terminal SUCCEEDED; root verified the eight artifact hashes.
- [x] Five jobs done at attempts=1; batch 1 (run logs 1-3) and batch 2 (one disclosed post-terminal audit row 4) acknowledged with exact-ID readback; batch 1 unchanged.
- [x] Owned collection and run page created under a positively read parent; no-new-data probe: 0 HTTP attempts, 0 appends.

- [ ] Full live-procedure acceptance is NOT complete: non-cumulative attempt cap, non-durable ledgers, post-hoc ownership guard, unknown helper hash, stop rule breached. 27/30 and counts withdrawn; allowance closed at 0.

Docs: https://github.com/jhinezeal123/kaggle_token/blob/main/agent_platform/docs/NOTION_LOG_LIVE_EVIDENCE.md


- [x] Local proposal Training resume (local synthetic CPU only): 576 passed / 4 env-gated unpassed.
      Code 4d5c512, docs correction 6fca18f, [TRAINING_PROPOSAL_EXECUTION.md](https://github.com/jhinezeal123/kaggle_token/blob/main/agent_platform/docs/TRAINING_PROPOSAL_EXECUTION.md)
      Open gates: competition data/dependencies, Kaggle submit/cancel/latency, cross-provider
      transport, real second-device Tailscale, automatic Analyst loop, native BYO agent.
- [x] Local Notion human Notes backend/API/CLI (cached read-only imported history plus manual bounded refresh): 640 passed / 4 env-gated unpassed.
      Code 98d468d (reviewed slice 4cb), [NOTION_HUMAN_NOTES.md](https://github.com/jhinezeal123/kaggle_token/blob/main/agent_platform/docs/NOTION_HUMAN_NOTES.md)
      Open gates: GUI handoff, live Notion import, export, comment import, author mapping, automatic polling; M5 overall remains open.

- [x] Owner proposal approval GUI integrated into latest main and verified: 288/288 browser checks on the local CPU fixtures (real OS exit 0, 232.8 s of a 600 s deadline) at `52b6170` — see [PROPOSAL_APPROVAL_UI.md](https://github.com/jhinezeal123/kaggle_token/blob/main/agent_platform/docs/PROPOSAL_APPROVAL_UI.md). Live agent/Tailscale gates stay open.
- [x] Measured request results API: evidence and metric pins verified; 669 passed, 4 environment skips remain unpassed; integration checks: 30 passed. [Usage](https://github.com/jhinezeal123/kaggle_token/blob/main/agent_platform/docs/MEASURED_REQUEST_REPORTS.md). Live gates remain open. Published as dac493e.

- [x] Scoped `request executions` CLI published as a17479a: one GET, owned API + real SQLite full-row immutability witness, 6 passed; 22 CLI + 1 architecture checks accepted. Live/manual gates open.
- [x] Cached Notion team notes in the run inspector published as 389a352 (docs/NOTION_NOTES_UI.md): owner+actor scoped panel, revision history, 60 s cached-read bound; local 312 Notes + 288 proposal + combined 69/58 checks, OS exit 0. Live/manual gates open.
- BYO local agent CLI (`c63a2b9`) + `docs/BYO_AGENT_CLI.md`: AGENT_CLI_* opt-ins, native argv, both-route
  owner guard; 10+9+13+1 fixture checks; live GUI/member links open.
