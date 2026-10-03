# N2 CORE — bounded automatic log-delta queue and the logs-aware binding lifecycle

This note documents the N2 CORE slice that was prepared in the local
`codex/notion-log-queue` worktree. It is **prepare-CORE, not a feature
completion**: nothing here is reachable from the product yet, no lane calls the
producer, and no macro item (M3/M4/M5 or the overall Notion log-mirror checkbox)
is marked by it. The wiring task — bootstrap dequeue, API/CLI/GUI surface and the
rate-gated tick — is still owned by the root and is deliberately absent.

## What the producer is

`NotionLogService.queue_changed_logs(*, limit=MAX_DELTA_CANDIDATES)` queues the
log delta of runs whose retained local logs moved past their acknowledged
sequence. It reads and queues only:

- it never touches the transport, never opens a job scope and never issues an
  HTTP request while merely deciding what to queue;
- it never raises for a workspace whose binding is missing, disabled, not READY,
  has no data source, or has no ACKed page mapping for the run — such a pass
  returns an empty result and does no work;
- one pass considers at most `MAX_DELTA_CANDIDATES` (10) runs and creates at most
  that many durable intents, in a single short workspace transaction.

`SQLiteNotionLogStore.ready_delta_run_ids(*, limit=10)` is the read-only view of
the same bounded candidate set, for diagnostics and for tests.

## The candidate query is narrow on purpose

A run is a candidate only when all of the following hold, evaluated inside the
workspace's own SQLite file:

| Condition | Source |
| --- | --- |
| the binding is enabled, `collection_state='READY'` and has a data source | `notion_mirror` |
| the run's page mapping belongs to the **current** binding revision | `notion_run_mirrors.binding_version` |
| that mapping is acknowledged (`create_state='ACK'`) with a non-null page id | `notion_run_mirrors` |
| the raw retained log maximum sequence exceeds the acknowledged sequence | `run_logs` via its `(run_id, sequence)` primary-key index |

Eligibility of the durable log row itself is equally narrow:

- a run with no log row yet (never synced) is eligible;
- a `SYNCED` row with a clean toggle phase is eligible when new logs exist;
- a `PENDING`/`RUNNING` row is eligible only while **its own queue intent is
  still unsettled** — `pending`, or `running` even with an expired lease, because
  `dequeue` re-claims exactly that row — and then it is *coalesced* rather than
  duplicated. No second job is ever created, whatever the lease says: the lease
  is fenced where it matters, at dispatch time, by the store's `begin`. The
  producer never revives, rewrites or cleans up that claim.

Everything else is excluded and untouched: `WAITING_USER` and `ERROR` rows,
a toggle phase of `SEND_INTENT`/`UNCERTAIN`/`WAITING_USER`/`ERROR`, any pinned
`pending_phase` (including a `PREPARED` batch), and a settled or absent intent (a
`PENDING`/`RUNNING` row whose job row is missing, `failed` or `done`). Those
shapes need an explicit owner decision, so the automatic path never re-sends,
never resets and never clears an ambiguity.

Ordering puts runs without an unsettled intent first, so a pass that finds only
runs that are already queued reports them as coalesced without creating anything.
That is what keeps a long workspace from starving its own remaining runs.

## Typed result

`DeltaQueueResult(candidates, queued, coalesced)` carries the run ids in query
order plus `queued_count`/`coalesced_count`. The caller can log or assert on the
result without reading any further state, and the lane will translate `queued`
into one durable `notion.logs.sync` job per run through the existing
`queue_sync` idempotence.

## Binding lifecycle is now logs-aware

`SQLiteNotionMirrorStore.configure` (the one shipped code path that changes the
binding revision) now treats run-log jobs exactly like the mirror jobs:

- a **pending** job of any Notion job kind — collection initialize, runs sync or
  logs sync — is retired with `last_error='Notion binding revision changed'` when
  the revision changes;
- a **running** job of any of those kinds refuses the change, including one whose
  lease already looks expired but which no worker has settled, so a dispatched
  remote write can never race a rebind;
- the durable log rows are never rewritten or deleted by a rebind. Pins, the
  acknowledged cursor, ambiguity evidence and old-revision history stay byte
  exact, and the automatic query only ever considers the new current ACKed
  mapping.

There is no `disable()` method in the shipped store: disabling is an
out-of-band `enabled=0` row update. The producer treats that state as "no
candidates", and any future disable entry point must reuse the same running-job
refusal — that remains a wiring-task item.

## Cost, stated honestly

- `LIMIT 10` bounds **the returned candidate list and the number of new intents
  per pass**. It does not bound the rows the query examines, and no `O(10)` read
  or wall-cost guarantee is claimed.
- The per-run delta check is a `MAX(sequence)` over `run_logs`, served by the
  covering primary-key index on `(run_id, sequence)`: there is no cumulative or
  unbounded scan of a run's log history and no per-log-line work anywhere.
- The real query plan (`EXPLAIN QUERY PLAN`, temp workspace at version 10) is
  `SEARCH m USING INDEX sqlite_autoindex_notion_run_mirrors_3 (binding_version=? AND remote_page_id>?)`,
  `SEARCH s USING INDEX sqlite_autoindex_notion_log_syncs_1 (binding_version=? AND local_run_id=?) LEFT-JOIN`,
  `SEARCH run_logs USING COVERING INDEX sqlite_autoindex_run_logs_1 (run_id=?)`,
  `SEARCH j USING INDEX sqlite_autoindex_jobs_1 (id=?)`, then
  `USE TEMP B-TREE FOR ORDER BY`. The pass may therefore visit every mapped run
  of the current revision before the limit applies: it is an **indexed scan over
  mapped runs**, not a hard ten-row examination.
- Measured locally on a temporary file with 100 mapped runs, 4000 retained log
  rows and 40 eligible runs: the raw candidate SQL ran at 0.35 ms median
  (1.31 ms max) and the full `ready_delta_run_ids(limit=10)` call, including the
  binding read, at 3.6 ms median (7.9 ms max). This is a read measurement on a
  local file only — no dispatch, no HTTP, no production SLO and no fsync of the
  queue transaction — and it is not a workload benchmark.
- That indexed mapping scan every ~10 s is accepted for the initial wiring.
  No generic cursor, new index or migration is needed, and none was added.

## Non-goals

- No provider call, no credential read, no schema change (workspace version 10
  is sufficient; there is no migration, drop or rewrite), no backup/export
  change, and no catalog change.
- No `disable()` method: the shipped store has no product path that flips
  `enabled`, and none is added here. Any future disable entry point must reuse
  the same running-job refusal — a wiring-task decision.
- Not implemented here: the lane dequeue and dispatch, the API/CLI/GUI surface,
  the rate-gated tick and workspace rotation. Until those land, a run's delta is
  queued only by an explicit owner `request_sync`.

---

# N2 WIRING — the queue inside the app lane, the scoped surface and the desktop panel

This section records what the wiring slice added on top of the core above. The
core's guarantees (fail-closed redaction, the pinned batch as the only
authority, `run_logs` never rewritten, the running-job refusal) are unchanged;
this slice only gives them a lane, a tick and a scoped surface.

## Composition lives in one place

- `WorkspaceRuntime.notion_logs: NotionLogService`, composed in
  `Platform.workspace()` from that workspace's own `SQLiteSession`, its own
  `JobQueue`, the one shared `self.notion_transport` and the existing
  `WorkbenchStore` log reader. No second session, token, HTTP client, scheduler,
  daemon or queue was added, and no core module imports HTTP or SQL.
- `Platform._notion_configured = bool(settings.notion_api_token)`: with no token
  configured, no integration intent is ever created and no vendor call is
  possible from the tick.

## One lane, three kinds

- `_NOTION_JOB_KINDS = ("notion.collection.initialize", "notion.runs.sync",
  "notion.logs.sync")`. The existing single `_notion_worker_lock` and one
  non-daemon worker per attempt are unchanged, including the existing
  `ailab-notion-*` thread naming (`notion.logs.sync` → `ailab-notion-sync`).
- `_notion_service(runtime, kind)` resolves exactly one service per kind
  (logs → `notion_logs`, the two mirror kinds → `notion`, anything else →
  `None`). An unknown kind is failed closed with `NOTION_UNKNOWN_JOB` without
  opening a job scope, reading a credential or reaching a transport.
- The attempt budget is unchanged: `min(50 s, remaining lease − 10 s
  finalization margin)` taken from `service.transport.job_scope`.
- Rotation: the workspace the lane starts scanning from advances past the
  workspace that **actually claimed** a job, and each workspace keeps its **own**
  kind cursor that advances only when that workspace really claimed a kind. This is
  deliberately not one shared kind cursor: with three workspaces and three kinds a
  single shared cursor advances in lockstep with the workspace index, so every
  workspace would pin one fixed kind forever and a workspace with a continuous
  metadata stream would never serve its own log jobs. These are small ints and one
  small dict under the existing lock — no new queue and no new framework.

## The automatic producer

- `_queue_notion_log_deltas()` runs at the start of the existing
  `_dispatch_jobs()` tick, before the lane.
- Bounded three ways: at most one workspace per tick, at most one pass per
  workspace per `_NOTION_LOG_QUEUE_SECONDS = 10.0` monotonic seconds, and the
  core's `queue_changed_logs(limit=10)`. The interval is claimed *before* the
  pass, so a failing pass is still rate-gated and the next tick moves to the
  next workspace.
- It is a short local read/queue in the workspace's own SQLite file: no job
  scope, no provider call, no credential read, and no lock held across I/O — the
  lock covers only the rotation and timestamp ints.
- A workspace whose pass raises is logged with a static message and skipped; the
  tick continues and other lanes (`run.submit`, `run.cancel`, account refresh,
  tracking) are dispatched afterwards as before, so the producer can never block
  them.
- It never calls `request_sync`: an uncertain, error, waiting, pinned or
  disabled shape is left for an explicit owner action, and an unsettled intent
  is coalesced by the store instead of being duplicated.

## Shared API surface

- `GET /v1/workspaces/{ws}/runs/{run}/notion/logs` — scoped membership and
  `rt.runs.require(run_id)` run first, then a cached projection through the
  explicit allowlist `_NOTION_LOG_STATUS_FIELDS`. It deliberately omits
  `recovery_reason`, `toggle_marker` and the pinned batch (`pending_payload`,
  `pending_sha256`, `pending_marker`, `job_id`), so no projection can echo them.
  Zero vendor calls, zero writes, zero state changes.
- `POST .../notion/logs/sync` → 202 and carries **no fields**: an absent body or
  `{}` is the whole command, and anything else (an extra field, an actor, a
  credential) is refused with a static 400 before anything is queued. Workspace
  owner (`scoped(..., owner=True)`) **and** `require_shared_credential_owner` (the
  configured coordinator in shared mode), then `rt.runs.require(run_id)`, then the
  body contract, and only then the durable write. A refusal therefore happens
  before any workspace-file write and before any vendor call, and a second request
  coalesces onto the same intent.
- `POST .../notion/logs/confirm-absent` → 202 with a strict bounded reason. Both
  log commands are read through one small private bounded body reader (a 4096-byte
  stream cap, static 400/413 errors, no echo of any submitted value); the body is
  parsed **after** the actor, the scoped owner, the shared credential owner and the
  exact run have all resolved, so an unauthorised, missing or cross-workspace caller
  cannot reach the parser or change a single row. The confirmation itself must
  carry exactly one `reason` string of 1–200 characters, and the service re-checks
  the raw value (blank, control characters, credential shape) before recording it.
- Confirmation is an explicit owner action for one exact parked phase, and it is
  **not** a no-op: the core resets that settled ambiguous phase and queues one new
  durable attempt that reuses the same pinned batch. It is never derived from a
  read-back, there is no default-true path, and a dispatched write (`SEND_INTENT`)
  is always refused until that attempt settles. The panel therefore asks an owner
  to inspect the run **page** when `toggle_phase` is `UNCERTAIN` (no logs section
  may exist at all) and the existing logs **section** when `pending_phase` is
  `UNCERTAIN` (the section exists, the batch may not).
- Error mapping is the app's existing one: 404 not-found, 403 permission, 409
  conflict, 400 validation.

## CLI

- `notion logs-status RUN_ID`, `notion logs-sync RUN_ID`,
  `notion logs-confirm-absent RUN_ID --reason REASON`, reusing the existing
  `--workspace` scoping and the scoped `ApiClient`, with `--json` or text output
  and non-zero exits (4 for a 4xx, 5 for a 5xx, 2 for local validation). No
  global install, no shell profile, no daemon and no direct database access.
- The CLI authenticates with `AGENT_PLATFORM_SESSION`/`AGENT_PLATFORM_CSRF` only
  and cannot present the single `tailscale-user-login` header that shared mode
  requires, so its owner paths are exercised against the local-mode coordinator.

## Desktop GUI

- A dedicated `NotionLogMirrorPanel` nested inside the existing
  `NotionRunMirrorPanel`, using that panel's existing props
  (`workspaceId`/`runId`/`workspaceRole`/`canAdminIntegrations`). `App.tsx` and
  the shared stylesheet are untouched; the panel ships its own small CSS file.
- Collapsed by default (`<details>`), reading cached state only over the scoped
  GET: 3 s while active, 10 s while idle, paused while the tab is hidden, at most
  one GET in flight per scope, and every response, notice and error fenced by a
  WS+RUN scope **and** a growing generation taken before the await and re-checked
  after it. A superseded poll never issues a request for a scope it no longer owns,
  an owner write invalidates the pre-write generation before its POST, and the
  post-write refresh waits for a read already issued for that scope instead of
  stacking a second GET. A held request for one run can neither publish into, block
  nor clean up another run's panel, and a 401/403 stops the loop for good — only the
  explicit Retry control restarts it, with a fresh generation.
- The controls render only for `workspaceRole === "owner" &&
  canAdminIntegrations === true`; the ambiguous-recovery path requires an
  explicitly checked box plus a 1–200 character reason, is withheld entirely while
  a dispatched write could still be in flight, and says plainly that confirming
  queues one new durable attempt on the same pinned batch. No sample data, no
  mobile layout and no new dependency.

## Still out of scope

- No Notion inbound notes/comments, no health history, no Training proposal
  execution, no migration to live Kaggle parity, no TS Serve two-device or OS
  isolation.
- No new table, column, index, migration, backup/export or catalog change:
  workspace schema version 10 already carries `notion_log_syncs`.
- The tick cadence is the existing 0.5 s coordinator loop and the producer's own
  gate is 10 s per workspace; both are wall-clock monotonic inside one process.
  No production load, latency or cross-process guarantee is claimed.
- **GUI evidence: a headless desktop-layout browser run now passes.** The local review
  receipt `_n2_receipts/desktop_qa_notion_logs.json` (outside the tree, alongside the
  other review logs) records 32 checks, one own PID, exit 0,
  the panel's sha256 and each bundle's sha256. It mounts the *built* panel component
  from `frontend/src` (bundled by the pinned Vite, not a copy) against a loopback stub
  API that holds requests on demand, and it measured: the toggle collapsed by default
  with a real cached summary; one GET held open while an owner POST for the same run
  still completed and while a second run kept reading; **max concurrent GET per scope
  = 1** for all three scopes, with the held GET's stale pre-write body never
  overwriting the post-write state; polling stopping while hidden and resuming when
  visible; a 401 stopping the loop with no silent restart on a visibility change and
  an explicit Retry restarting it; a POST held across a run change being rejected; a
  403 write surfacing its error and clearing busy; the confirm control offered with a
  phase-specific inspection instruction and withheld while `SEND_INTENT` is in flight;
  and a member seeing cached state with no owner control. The two deliberate 401/403
  responses are separated from real console errors, and the run fails on any other
  console or page error.
- This is still a **headless desktop-layout check, not a manual visual review**: it
  drives the component in isolation against a stub, not the whole app through a real
  workspace, and it supports **no narrow, mobile or touch claim** and no live Notion
  traffic. The screenshots in the same directory are that layout at 1280×900 only.
- **Composition evidence: the same panel, now inside the real dashboard.** The isolated
  check above cannot show that `App` ever mounts the panel, so a second harness
  (`tests/desktop_qa_notion_logs_integration.py`) serves the **built frontend**
  (`frontend/dist/index.html`, the normal entry and `App`) from the **real FastAPI app**
  on loopback over a real temporary SQLite catalog plus real per-workspace SQLite files,
  and drives it with the installed Chromium. Receipt:
  `_n2_receipts/n2-integration-qa-report.json` (91 named checks — 30 owner / 42 roles /
  19 switch — zero failed, one own PID, exit 0, 39.8 s, source and bundle sha256s,
  screenshots at 1440×1000 and 1366×900) with the raw console in
  `_n2_receipts/integration_all.txt`. It records: real `App` navigation selecting a
  workspace and a run; the log section **nested inside `NotionRunMirrorPanel`** and nowhere
  else in the document, collapsed by default, with the cached summary visible while
  collapsed and the acknowledged cursor / pinned batch / freshness grid after expanding;
  the owner's "Sync this run's logs" reaching the real route and answering **202**, leaving
  exactly one durable `notion.logs.sync` job row for that exact run in SQLite, with the
  follow-up read recovering the new queued state; a foreign `Origin` still refused with
  403; a member, a viewer and an owner **without** the capability each reading the same
  cached state with no write control rendered, and each refused with 403 by a direct POST
  (with the configured origin too) leaving the job table unchanged; and switching between
  two runs and two workspaces moving the panel with the selection, with no read issued for
  the abandoned workspace. No console or page error, no `NaN`/`undefined` and no horizontal
  overflow at either width.
- Fixture versus real, stated exactly: workspaces, runs, the `notion_mirror` binding, the
  run page maps, the `notion_log_syncs` rows and the `run_logs` rows are **fixture rows
  written into the temp workspace files**; everything the browser rendered came from the
  real app reading them. Identity is real catalog membership plus the shared-mode header
  injected by the QA loopback shim, which also rewrites **only its own loopback origin** to
  the configured origin because production serves this app from that origin (a different
  origin is forwarded untouched and still refused, as the 403 check above proves). The
  provider adapter is a deterministic fixture that recorded **0 calls** and the coordinator
  loop is never started, so the queued job stays durable and undispatched by construction —
  this is not live Notion traffic and **not G3 multi-device evidence**. Windows-only local
  auth smoke, desktop layout only, no mobile/touch claim, no production load claim, no
  full-suite claim (the wiring and regression receipts stand separately).
- **Correction to that composition bullet, then the final acceptance run.** The bullet above
  compressed two different refusals into one claim: it said the member, viewer and
  capability-less owner were each refused *"with the configured origin too"*, but only the
  `sync` POST actually carried an `Origin` header. `confirm-absent` was refused **without** an
  origin, so its 403 could have come from the origin guard instead of the authorization check
  it was meant to prove. The earlier text is left as written; the gap is closed by three added
  checks — each identity now sends the same bounded `confirm-absent` write **with**
  `Origin: <configured public URL>` and must still get 403, with the durable job table and both
  cached rows unchanged — so `roles` is 45 checks and the integration smoke is 94, not 91.
- Local `codex/notion-log-queue` now sits on the published main `0bca0715` (tree
  `1edb5c9039612e0fcba9e5c56a20fd9b09f2f2bf`) plus the replayed `96dce51` (core) / `f06db08`
  (wiring) / `ff3dd78` (integration QA) and local QA/doc commits. All **15** files those commits
  own are byte-identical to their pre-rebase versions — compared by git blob id, 15 identical
  and 0 different, including the panel (`1cf2524c2c92…`), the two N2 persistence modules, the
  ports file and the wiring. On disk, four of them differ only in line endings because
  `core.autocrlf=true` re-checked them out during the rebase, so their *working-tree* sha256
  moved from the LF values quoted earlier (`NotionLogMirrorPanel.tsx` `5c495d0c…` →
  `a5f97bd3…`, `notion-logs.css` `9c37c992…` → `c6f65a79…`): same blobs, no content change.
  `App.tsx` is now main's version (`fe2bcb8a…`), whose change is the global-bootstrap
  single-flight and the "Checking connection…" rail text; it does not touch the panel
  invocation, and the panel keeps its `key`, `workspaceId`, `runId`, `workspaceRole` and
  `canAdminIntegrations` props.
- **Full platform suite, run once on that frozen source:**
  `.venv\Scripts\python.exe -m pytest agent_platform/tests -q -rf -p no:cacheprovider` →
  `516 passed, 4 skipped, 1 warning in 382.13s`. The real OS exit code is **0**, read through
  kernel handles opened while the run was live (the venv launcher pid 11464 *and* the pytest
  process pid 20540, both exiting together), not inferred from an empty dump. The four skips are
  named, not assumed: `test_accounts.py::test_kaggle_collector_output_path_rejects_symlink_escape`
  (Windows symlink creation unavailable),
  `test_backup.py::test_backup_and_restore_reject_symlinked_managed_artifact_paths`
  (WinError 1314),
  `test_tracking.py::test_pinned_wandb_0300_private_scan_and_artifact_page_contract_without_network`
  (optional exact-pinned W&B SDK absent) and
  `test_workbench.py::test_posix_cancel_contains_runner_and_redirected_descendant`
  (POSIX-only, `skipif os.name == "nt"`). Two neighbouring tests that could have been mistaken
  for skips actually **passed** here: the Windows-junction rejection and the Job-Object
  exact-child-tree exit. All four skips remain unpassed, none is reported as a pass, and nothing
  above claims more than this host verified.
- Legacy self-checks, mock/internal coverage only: `python test_sessions.py` → `OK (0 fail)`,
  `python test_proxy_pool.py` → `PASS: lan thu lai dung ket noi MOI, ca chong chet da bi don`,
  both with real OS exit code **0**; neither script's `--live`/network path is reachable without
  an explicit flag, and neither was given one. `npm run build` on the combined source → exit 0,
  `dist/assets/index-BIjFOm34.js`
  `24703b06b4bc3b8de983ebb399ffb6a3c88aa4388a6ec001fa5e84fbfee0cca3` (240.14 kB),
  `dist/assets/index-PeKKBnG4.css`
  `9ac0c8546ce9174d5fe9a5c0f13aabf6b833dfba230e86e7fdd772523e0de8f4` (unchanged from the
  pre-rebase build, as expected for a TypeScript-only App change) and `dist/index.html`
  `41e2b58477436c06a913cce83e64f6ed7131bf625ddcb422d22d5d542b215a1d`.
- **Final full-app smoke on that build: 94 checks, 0 failed** — owner 30, roles 45, switch 19 —
  OS exit 0, 52.51 s, runner pid 19064, source HEAD `ff3dd78c53e1ba644f958f3d1b9f316cd76a5570`
  (tree `37277e7f1e14612c921bea2f7fcbb113b04ef33f`), harness sha256
  `fa4d1fb09b44011b8f00db1a55f37ae7be1219a75579855b4e9d8db98f5bbda2`, report
  `_n2_receipts/n2-integration-qa-report.json`, raw console `_n2_receipts/final_integration_smoke.txt`,
  five screenshots at 1440×1000 and 1366×900. Nesting is asserted from the live DOM
  (`mirror_panels: 1, log_panels: 1, document_log_panels: 1, inside_mirror: true, open: false`),
  the three browser profiles were removed, and no temp directory of this run survived. The
  fixture-versus-real split, the offline adapter (0 calls), the unstarted coordinator loop and
  the loopback-origin rewrite are unchanged from the bullet above. Honest bookkeeping: the final
  run overwrote the earlier report JSON and screenshots at the same paths, so the pre-rebase
  totals (91 checks, 39.8 s, exit 0) survive only in `_n2_receipts/integration_all.txt` and in
  this document; the isolated 32-check component QA was **not** repeated because the panel blob
  is unchanged. Still not covered: multi-device Tailscale G3, narrow/mobile/touch layout, live
  Notion or Kaggle round trips, and any production load or latency claim.


