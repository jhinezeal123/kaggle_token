# Simplified platform implementation checklist

Target: [ARCHITECTURE_PROPOSAL.md](ARCHITECTURE_PROPOSAL.md), accepted revision 4, 2026-09-30.
Owner chose Python, one coordinator PC, SQLite, no rented host, GUI and CLI.
Revision 4 structure is the accepted target. Acceptance records direction, not implementation completion.
No calendar estimates: complete the next dependency-ready slice, validate, record exact evidence.

## M0 — shared target

- [x] Record accepted economic constraints and GUI/CLI requirement.
- [x] Draft four backend responsibilities, module tree, minimal storage and removable components.
- [x] Refine project-scoped CLI, NotebookEnv, preflight/checkpoint/migration, agent CLI adapters,
      SQLite/Notion/W&B field ownership and KRun source review in RUNTIME_AND_INTEGRATIONS.md.
- [x] Record owner confirmation: Notion paid/education available.
- [x] Replace active PostgreSQL/OAuth gates; retain historical evidence below.
- [x] Owner accepted revision 4 structure and SQLite single-PC target, 2026-09-30.
- [x] Publish revision 4 proposal/checklist/UI for review to existing [PR #1](https://github.com/jhinezeal123/kaggle_token/pull/1)
      and shared objective [issue #2](https://github.com/jhinezeal123/kaggle_token/issues/2).
- [x] Redesign the illustrative desktop UI using the owner-requested design skills; one subagent
      completes polish and the parent independently verifies interactions, visual states and performance.

## M1 — durable SQLite and one app

- [x] Keep domain invariants/useful services; migrate callers before deleting speculative interfaces.
- [x] sqlite3 catalog + physical file per workspace; known-ID routing and generated path validation.
- [x] Minimal schema with app-managed version/migration; short transactions, foreign keys, busy timeout.
- [x] Run/job/event atomic creation; exception rolls back all changes.
- [x] Idempotency conflicts/races and stale cancel/snapshot version checks.
- [x] Real temporary SQLite integration: isolation, rollback, locks, claim tokens, restart, migrations.
- [x] Single scheduler lock, one startup command, orderly shutdown; no extra scheduler in CLI/MCP.
- [x] Recover interrupted/ambiguous submissions without blind external retry; uncertain jobs are quarantined.
- [x] Serve GUI with API; GET reads persisted state and does not invoke compute/LLM.
- [x] Remove platform PostgreSQL/SQLAlchemy/Alembic setup/dependencies/CI after SQLite parity tests.
- [x] Preserve legacy Kaggle entrypoints; no implicit import of old PostgreSQL data.

Acceptance: API workspace survives actual app restart and is isolated from another workspace;
no external DB service required. Memory fixtures are not persistence acceptance.

M1 implementation evidence, 2026-09-30:

- `python -m pytest -q agent_platform/tests`: **33 passed**, with one upstream Starlette/httpx deprecation warning. All storage acceptance tests use temporary SQLite files; focused memory-contract tests verify ambiguous submits stay non-runnable and quarantined stale claims cannot revive them. Coverage includes migration v1→v2 preserving existing experiment/job rows, repeated migration, READY-workspace startup migration, GET does not migrate, real API process stop/restart and durable runs/comments, same-origin GUI and asset serving after build, independent workspace files, unknown-ID non-creation, real FK rejection, concurrent same-key launches (12 calls/8 threads, one run/job/event), rollback across run/job/event, bounded SQLite busy wait, stale writes/frozen specs, job claim concurrency/fencing/backoff, no retry for ambiguous submit, startup recovery to SUBMISSION_UNCERTAIN with its job quarantined, two coexisting workspace records with one unavailable file, recovery from restored SQLite backup, and same-process coordinator-lock exclusion/release.
- Parent independently verified on disposable SQLite/lock files: 8 concurrent workspace migrations/four threads, v1→v2 preservation, pragma settings, rollback/integrity/FK checks; 12 concurrent idempotent launches/four threads; concurrent claim uniqueness, stale lease-token rejection, renew/ack, expired submit recovery; separate-process lock collision and OS release on killed owner; repeated startup does not recreate a missing historically READY database, healthy sibling remains usable, explicit recovery rejects missing file, and restoring the exact backup restores prior history.
- Parent verified lifecycle failure safety by injecting `scheduler.stop()` failure while the thread remained alive: shutdown raises and retains the OS lock; after restoring normal stop, a fresh coordinator acquires it successfully.
- Parent ran `python test_sessions.py`: all **30 assertions passed**, 0 failed; `python test_proxy_pool.py`: passed. Parent's real-browser smoke used temporary SQLite and a separate API process; create/pending/error/cancel/restart plus all 5 MCP calls passed with no page errors.
- `python -m compileall -q agent_platform`: passed.
- `npm.cmd ci --include=optional` in `agent_platform/frontend`: passed, 26 packages installed, audit reported 0 vulnerabilities. `npm.cmd run build`: passed (TypeScript + Vite production build).
- One real uvicorn API process test creates workspace/experiment/run/comment, serves the built GUI and bundle asset, stops cleanly, restarts on the same temporary files, and reads the same queued run/comment. Runtime health reports SQLite, scheduler owned, and execution disabled. No provider call or result is simulated.
- First implementation of missing-READY recovery was found by parent to recreate an empty DB on a second restart. It was corrected using retained catalog schema_version as the historical-database marker; worker regression covers two restarts and restore, parent independently repeated three fresh restarts and verified original experiment/history returned after restore.
- A parent review found the memory fixture could requeue a submit after quarantine through a stale claim. Memory queue now uses claim tokens, rejects stale `ack`/`fail`, and suppresses retries for `run.submit`; focused regressions and the full 33-test suite pass.
- Platform PostgreSQL compose, SQLAlchemy/psycopg/Alembic dependencies, Alembic migration files and PostgreSQL CI service were removed after the real SQLite parity suite passed. No legacy root Kaggle entrypoint or user PostgreSQL volume was modified or imported.

## M2 — GUI, CLI and local execution

- [x] Three GUI sections with workspace/data/evaluation/run detail tabs.
- [x] Shared API client for CLI/MCP; argparse, exit codes, --json and local workspace/URL config.
- [x] Project venv/activation only, no global install/PATH/profile/service/autostart; command process exits.
- [x] Explicit serve/watch/follow command lifecycle and project/shell scope tests.
- [x] CLI workspace create/list/use, ask, runs list/watch, run show/logs/follow/cancel, notes/comments.
- [x] Durable request/stage progress and pending/error/waiting reasons in GUI/CLI.
- [x] Immutable source/notebook/script/config/input/output/evaluation bundle.
- [x] Renderer with protected CONFIG/INSTALL/RUN/RESULT cell IDs/hashes; declared Python workload modules are pinned.
- [x] Training/ETC selector, subtype-specific schemas/resources, strict declared result validation.
- [x] Real bounded preflight on matching environment; failed preflight blocks main run, scope preserved.
- [x] Declared training recipe checkpoint save/restore, atomic write/hash/durable copy/retention; kill-recovery acceptance.
- [x] Local subprocess runner with timeout; processing without a metric is supported.
- [x] Slow preparation/execution does not block monitor/cancel/API; bounded I/O tasks.
- [x] Incremental log/metrics, freshness, evidence-based ETA.
- [x] Validate collected outputs before success; missing/malformed manifests are errors.
- [x] Cancel ack distinct from termination; completion race and restart acceptance.
- [x] History/comments/code/diff/output/report available in both GUI and CLI.
- [x] Bounded poll/watch/tail, inactive-tab pause; remove SSE/event broadcast dependencies.
- [x] Measure feedback and local p95 response under a four-client workload; record actual latency.
- [x] Real local end-to-end through API/CLI; frontend build and browser smoke pass.

Acceptance: CLI-created real local job appears in GUI, yields verified artifacts/report and survives
restart. Also test malformed output/cancellation. Fixture agent text does not satisfy M4.

The agent-connector start/stop/profile-authorization portion originally grouped with this command
lifecycle is moved to M4/G4 with the actual agent CLI adapter and authorized-job acceptance. M2
implements truthful `WAITING_USER` plus the missing profile/action; it does not launch or simulate
an agent connector.

Earlier M2 verification runs, 2026-10-01 (partial runs superseded by final acceptance below):

- `.venv\Scripts\python.exe -m pytest agent_platform/tests -q`: **60 passed**, one upstream
  Starlette/httpx deprecation warning, 57.22 s. This includes new real-Platform tests for claim
  expiry during environment preparation and cancellation/quarantine during that preparation; the
  launch path now rechecks the exact claim and durable run state immediately before submit.
- `npm.cmd run build` in `agent_platform/frontend`: passed (TypeScript + Vite production build).
- Four-client local feedback measurement used a separate uvicorn process, temporary SQLite
  catalog/workspace and four real local CPU jobs, all verified SUCCEEDED before shutdown. 120
  `GET /v1/workspaces/{id}/runs?limit=500` calls: median **21.23 ms**, p95 **48.37 ms**, max
  **90.73 ms** on this PC. The temporary database, process and artifact tree were cleaned.
- The parent independently verified a 14-check/0-failure desktop browser smoke on the immediately
  preceding UI source, including run switching, per-run delta logs, actual report preview, notes,
  dirty draft/workspace race handling, offline recovery and 1440 px overflow. The later UI delta
  changes comparison identity/reasoning, clarifies workspace-visible note wording, and recognizes
  ETC from the saved task subtype when notebook_type is absent; React production build passes after
  those deltas. A local repeat was not run because the ignored parent helper requires Playwright,
  which is absent from the project venv.
- Current tracked tests also cover CLI/API process restart, immutable bundle tampering, offline
  wheel pinning, training checkpoint equality/corruption, result identity, process-tree exit and
  cancellation-to-linked-resume. Remaining unchecked M2 criteria, especially combined CLI-to-GUI
  acceptance, final desktop accessibility/latency review and any additional parent findings,
  remain pending independent verification; no M2 checklist boxes are being inferred from this
  partial evidence.
- Follow-up safety slice, same date: generated notebook RUN now routes through the detached shared
  supervisor, which applies the smaller of the pinned manifest and caller-saved byte/timeout limits;
  the redundant best-effort `sitecustomize` output shim was removed. CLI global-switch/config
  failures now keep structured JSON errors, and omitted launch options preserve saved experiment
  defaults (including seed zero). Focused project-venv run
  `.venv\Scripts\python.exe -m pytest agent_platform/tests/test_workbench.py -q -k
  "generated_notebook_uses_shared_supervisor_and_effective_saved_cap or
  cli_json_normalization_config_and_project_errors or cli_json_errors_and_literal_double_dash or
  cli_omitted_launch_options_preserve_saved_experiment_defaults or
  local_bundle_enforces_declared_timeout_and_raw_output_limit"`: **5 passed**, one upstream
  deprecation warning, 2.94 s. The updated optional desktop harness also passed
  `python -m agent_platform.tests.browser_smoke --api-python .venv/Scripts/python.exe --width 1366`:
  disposable SQLite, real CLI-launched CPU run displayed in the built GUI, no browser errors or
  horizontal overflow. It does not close the remaining M2 criteria.
- Telemetry/request-history follow-up on the same date: `.venv\Scripts\python.exe -m pytest
  agent_platform/tests -q`: **67 passed, 1 skipped**, one upstream Starlette/httpx warning, 68.78 s.
  The single skip is the Linux-specific POSIX process-group descendant-cancel test on this Windows
  host; it is present for Linux CI, while the Windows Job Object process-tree test passed. This run
  includes live Training progress, measured MSE observations, evidence-based ETA and run-scoped
  history; request/stage detail API and CLI reads; and append-only telemetry validation. `npm.cmd
  run build` passed (TypeScript/Vite). Latest local browser command
  `python -m agent_platform.tests.browser_smoke --api-python .venv/Scripts/python.exe --width 1366
  --screenshots .runtime/m2-final-browser`: PASS, local API/SQLite/CPU run, no script errors or
  horizontal overflow, owned temp state cleaned. These do not constitute final M2 acceptance.

- Earlier worker verification, 2026-10-01: `.\.venv\Scripts\python.exe -m pytest
  agent_platform/tests -q`: **75 passed, 1 skipped**, one upstream Starlette/httpx
  deprecation warning, 110.78 s. The skip is the POSIX-only process-group cancellation test
  on this Windows host; Windows Job Object containment tests ran. This run includes real
  temporary-SQLite API/CLI execution, pinned bundles and local wheelhouse, malformed/failing
  results, failure/timeout checkpoint recovery, comparison API/CLI, ETC subtype contracts,
  output/time bounds, process-tree supervision, log cursor/retention, and scope tests.
- Earlier frontend build sample: `npm.cmd run build` in `agent_platform/frontend` passed
  (TypeScript and Vite 8.3.1; output `index-BaqCXSFw.js`, 176.36 kB).
- Final accepted M2 verification, 2026-10-01:
  - `..\.venv\Scripts\python.exe -m pytest agent_platform/tests -q`: **84 passed, 1 skipped**,
    one upstream Starlette/httpx deprecation warning, 78.62 s. The skipped test is the POSIX
    process-group descendant-cancel case on this Windows host; Windows Job Object containment
    tests passed. The Linux CI execution of the POSIX-specific case remains pending and is not
    represented as a pass.
  - Latest `npm.cmd run build` in `agent_platform/frontend`: passed (TypeScript + Vite 8.3.1; output
    bundle 179.32 kB JS / 18.03 kB CSS). `git diff --check`: passed.
  - Parent's local `.runtime/parent-m2/check_final_desktop.py` helper (ignored and not shipped)
    passed **39/39** checks after the final UI source: actual scoped CLI → API → temporary SQLite
    → built GUI; actual API restart; cross-experiment API/CLI/GUI comparison and source/config
    diff; mismatched scope suppresses score delta; verified notebook-cell downloads; log/artifact
    folding; keyboard focus; eight desktop width/theme overflow and contrast states; measured
    Training progress/freshness/ETA; CLI cancellation followed by verified checkpoint resume to a
    linked successful run. No page errors or external assets.
  - Parent's local delayed-response helper `.runtime/parent-m2/check_preview_race.py` passed
    **6/6**: artifact/diff pending feedback, stale artifact response isolation after run switch,
    comment scope, and comparison state. Preview/diff size and timeout limits were checked in
    source review; tracked project tests cover bounded workload I/O and execution time.
    Public API/CLI rejection tests passed **6/6**: missing recipe and unsupported provider return
    422 before any run/job/event is persisted; CLI emits structured JSON and exits 4.
  - Parent additionally passed saved ETC subtype/preflight defaults **3/3**, strict malformed ETC
    payload checks **4/4**, and slow preparation/cancel/pinned-artifact checks **8/8**. Real
    temporary-SQLite failure/timeout recovery preserved verified checkpoints; valid linked resume
    succeeded and corrupted checkpoint resume was rejected. Detached native/descendant output
    caps and timeout/tree-termination probes passed.
  - Parent's local helper `.runtime/parent-m2/check_latency.py` made 120 real
    `GET /v1/workspaces/{id}/runs` requests from four clients while four local CPU attempts were
    active (queued/running; the scheduler runs at most two at once): median **26.65 ms**, p95
    **63.20 ms**, maximum **84.08 ms** on this PC. This is a local sample, not a team-scale
    service guarantee.
  - Parent's structural scan found no HTTP, SQL, vendor SDK or concrete-adapter imports in 33
    application/domain/ports modules. `python test_sessions.py` passed all **30 assertions**;
    `python test_proxy_pool.py` passed.
  - M2 is accepted for the single-PC local CPU workbench. It does not implement external Kaggle
    execution, autonomous agent CLI execution, team/shared identity, or Notion/W&B/Tailscale
    integrations; those remain in later checkpoints. No CI result on this final unpublished head
    is claimed.

## M3 — Kaggle and accounts

- [ ] Narrow execution/inventory contracts, actual Local/Kaggle adapters; no empty future providers.
- [ ] Legacy account/auth/quota/session reuse; snapshot + async refresh and explicit errors.
- [ ] Fixed account grant, pinned bundle, exact kernel/version/session handle.
- [x] Persist intent before launch; reconcile uncertain submission, never blindly retry.
- [x] Observed remote identity is transactional: immutable provider IDs are committed with the run, UNKNOWN is absent rather than guessed, and stale, future or racing observations fail closed (source-specific 25 integration + 1 architecture case; live new-run identity proof and any backfill of historical `13ef` remain open).
- [ ] Query exact/historical terminal state, never infer from active-list absence.
- [ ] Verify cancel, collect logs/outputs/telemetry without requiring localhost callbacks.
- [ ] Recover after offline coordinator without duplicate submission.
- [ ] Account GUI parity and CLI list/refresh/recovery; no secrets in responses/errors.
- [x] Default MCP 7 tools; bounded cursor log section/get_log compatibility; legacy entrypoints until parity (7 tools over real stdio at `8eac7bc8`, bounded `run_get`; no live-cancel claim).
- [ ] SQLite delta log ingestion, replay/repeated-lines/rotation/gap/restart/multi-reader/flood tests.
- [ ] No 30-second log read or synchronous status on GET; bounded reusable upstream collector.
- [x] KRun-style project packaging, per-child account credentials, exact handle and outputs validated.
- [x] Live delta ingestion on a real session: first read persisted rows + watermark, immediate reread added 0.
- [ ] Measure refresh/submit/status latency before/after real upstream operations.
- [ ] Contract suite plus authorized credentialed smoke run/cancel/collect.
- [x] Record legacy test_sessions.py and test_proxy_pool.py results.

**M3 scoped live receipt — 2026-10-04 (source `ac6c2e1`, tree `cb0fd4d8`):** one bounded
production reconciliation cycle ran against an existing private live run
(`run_13ef567a6fa7404882bb654d062f11a2`, account `cnghunhtrung`) through the ordinary
service path `runtime.execution.monitor`, using the durable handle exactly as stored. No
Save/POST, no new launch, no cancellation, no manual SQL or receipt adoption.

- Missing-ACK recovery: `SUBMISSION_UNCERTAIN` → `SUCCEEDED` through the existing
  `_recover_save_receipt` path. Provider identity recovered and integrity-checked in the
  production-written `receipt.json`: version 1, kernel 136982660, session 355058895,
  script version 216340773, ref `cnghunhtrung/ailab-13ef567a…`; receipt hash bound to the
  immutable intent and to the protected source hash.
- Live delta: first read persisted 18 log rows (1466 chars) and watermark
  `2232:89bc17fdc7730563` under generation `…:v1:s355058895`; immediate reread added 0 rows
  with no duplicate sequences. The cursor matches an independent read-only probe of the
  same session.
- Result collection: primary metric `mse=1.2809149409224787`, progress 1.0, error null, and
  7 newly collected artifacts (checkpoint, report, result, preflight, completion, log,
  telemetry) whose hashes and sizes match the actual files.

Local verification at this source: one run at `ac6c2e1` executed the six focused tests
(including the architecture dependency-direction test) with exit 0 and empty stderr
(actual Python PID 20008, Python 3.12.3, pytest 8.4.2), and both legacy suites were re-run in
this same worktree with exit 0: `test_sessions.py` (30 assertions) and `test_proxy_pool.py`.
Earlier runs from the `D:\Documents\kaggle_token` directory covered different file hashes (all
five closure files differ) and are not claimed as coverage of this source.

Bounded at 29.7 s of a 120 s ceiling. The ledger recorded 2 production service operations
(monitor and repeat log ingest) under a 32-operation cap; that is a service-operation count and
not upstream HTTP accounting, and it is not a full budget-procedure pass. Exact upstream
accounting: 5 helper processes were invoked (exact count); the in-process HTTP request count was
NOT MEASURED, because the adapter dispatches through a pre-bound raw send that bypasses the hook
used. A figure of 27 is only a rough estimate of the upstream upper bound (5 x 3 helper HTTP plus
about 12 adapter reads) and is not proof that the cap was respected.

**Stays OPEN:** M3 overall. The Kaggle notebook itself did run with internet disabled, but a real
native agent CLI / second real-vendor CLI proof remains unverified with native budget 0. Also
open: second-device verification; uncertain-submission cancellation reconciliation
(`run_bd6e36ba76824f46aefbfca9db7ba2a3`) remains OPEN; `run.remote_ref`/`run.remote_run_id`
remain null after recovery (follow-up). The diagnostic Notion log proof and the empty-notes
connectivity check (0 characters imported) remain labelled separately from the historical W&B
reader proof, and none of them is this run's W&B result.

**G1-A manual — completed 2026-10-01:** using the already registered account in the M3 worktree,
`python -m agent_platform.apps.cli --project <M3-worktree> --json kaggle verify iyppxm.txt` returned
`verified: true` for canonical account reference `iyppxm.txt` and Kaggle username `iyppmx`. G1-A was
one bounded, read-only identity introspection. The owner later approved one private CPU synthetic
runtime diagnostic, with no internet, dependencies or data attachments, 20 steps, seed 17,
preflight, 60 seconds and 1 MB package/output. One normal CLI/API submission was accepted into the
durable SQLite run/job/event path (`run_ff6420bb2f54480e81839ea582ed0e6f`, idempotency key
`g1b-probe-iyppxm-20261001`). The approved run later reached actual terminal `SUCCEEDED` and produced
17 actual session log records. This latest owner-provided evidence supersedes the earlier ambiguous
SAVE/HTTP 403 status recorded below; no new Kaggle SAVE or cancellation was performed for this update.
The one-run allowance remains a separate policy fact and no unrelated sessions were touched.

**M3 preparation evidence, 2026-10-01 — not M3 acceptance:**

- Focused session-resolution, runtime-discovery reservation and gated API intent checks passed:
  **5 passed**, one upstream Starlette warning. The public test rejects disabled/mismatched account,
  missing account, GPU, wrong probe steps and preflight-off before creating a run; an enabled test
  policy queues only the ordinary SQLite run/job/event intent and makes no SDK call.
- Parent’s actual API/temp-SQLite browser checks passed: existing Resources flow **28/28** and
  refresh reload/pause/pending flow **9/9**. The reload check rehydrates a running refresh job,
  disables only its account row, resumes polling only while Resources is visible, and exposes a
  bounded history with no lease token. These are local metadata fixtures, not Kaggle calls.
- Parent’s actual quota-refresh acceptance used the saved gate identity and composed read-only quota
  adapter: refresh was accepted in **16 ms**, completed in **2.219 s**, and eight later GETs reused
  SQLite state without another Kaggle query. Only safe GPU/TPU quota projections were persisted;
  launch policy remained disabled. This is quota-read evidence, not execution acceptance.
- Parent’s actual local deployment-copy check executed protected CONFIG/INSTALL/RUN/RESULT cells;
  all four passed and emitted a real CPU synthetic result (MSE `1.2809149409224787`) with the
  pinned run ID. The original bundle manifest remained unchanged. This verifies the local wrapper,
  not Kaggle’s runtime, quota, kernel status, cancellation, logs or downloads.
- Parent’s SDK boundary probes used local loopback fixtures only: **8/8** operation-deadline,
  response-size, exact version request and no-retry checks passed; no Kaggle request was made.
  Parent also passed **14/14** malformed gate/identity JSON cases as disabled/unverified and **6/6**
  CLI setup/error cases, including project-specific `AGENT_CATALOG_PATH` and structured errors.
- Final project-venv command `.venv\Scripts\python.exe -m pytest agent_platform/tests -q` passed
  **134 passed, 1 skipped, 1 warning in 152.05 seconds**. The skipped test is POSIX-specific and
  is expected on this Windows host; Linux CI must execute it. The sole warning is upstream
  Starlette's deprecation notice for its httpx TestClient integration.
- `..\.venv\Scripts\python.exe test_sessions.py`: **30 assertions passed, 0 failed**;
  `..\.venv\Scripts\python.exe test_proxy_pool.py`: **passed**. These preserve legacy
  entrypoint behavior but do not establish Kaggle adapter parity.
- `npm.cmd run build` in `agent_platform/frontend` passed: TypeScript and Vite 8.3.1 / Node 24
  (2.58 seconds). `git diff --check` passed after the final edits. Earlier base checkpoint M2 CI at
  [run 36807305000](https://github.com/jhinezeal123/kaggle_token/actions/runs/36807305000) passed
  its Ubuntu backend (85 tests, one warning) and frontend build. No M3 CI run is claimed.
- Parent’s blocked-provider startup probe used temporary SQLite: startup returned in **31 ms**,
  the remote attempt stayed quarantined without redispatch, and a local synthetic run succeeded
  while the exact remote inspection was blocked. This verifies startup isolation only.
- Parent’s AST scan found **36 application/domain/ports modules** with zero imports of SQLite,
  SQLAlchemy, HTTP/FastAPI, Kaggle SDK or concrete adapters. This is a limited structural check.
- Parent’s real local runtime-probe producer/collector test passed **13/13**: exact built-in source,
  discovered Python validation, one-use consumption across restart, malformed-output rejection,
  and idempotent recovery after an interrupted profile write. It did not contact Kaggle. Parent’s
  real API intent test passed **13/13** with temporary SQLite and no upstream/network request;
  it used one explicitly injected offline SDK fixture call to exercise the normal adapter path. A disabled review
  package and exact workspace/experiment records are stored under ignored `.runtime/m3-g1-review`;
  `review.json` records sizes, hashes, command path and stop conditions. It contains no provider run.
- The gate CLI requires both `--enable` and `--authorize-launch` to change policy state. Current
  local `kaggle gate-status` confirms the policy is disabled, `max_runs=1`, `used_runs=1`, and
  `remaining_runs=0`; the runtime profile pins Kaggle Python 3.12.13. The owner-reported approved
  run above succeeded and yielded 17 actual session log records. No new SAVE or cancellation was
  issued for this GUI/account update.
- Remaining unchecked M3 acceptance includes provider cancellation terminal proof and checkpoint
  collection (the earlier statement that `KaggleNotebookEnv.collect_checkpoint` remains unsupported is
  **superseded**: the adapter now implements exact stopped-session checkpoint download with session/script
  pin validation and artifact hashing, and fixture coverage exists, while live stopped-checkpoint acceptance
  is still OPEN), full live log parity, measured upstream latency and terminal output collection acceptance.
  Provider ACK or absence from an active list is not terminal evidence. M3 is not complete.

**M3 account-root wiring and SDK boundary defect, 2026-10-03 — offline fix evidence:**

- **Account root configuration.** `AGENT_KAGGLE_ACCOUNT_ROOT` separates the owner account root (its
  `accounts.json` registry and credential files) from the source/bundle project root. Unset, it defaults to
  the project root, which preserves the previous single-root resolution exactly; a relative value resolves
  against the project root. `Platform` resolves it once and passes the same resolved root to both the launch
  gate and the local account inventory, so owner account actions and gate policy always agree, while the
  catalog and gate policy stay under the separate `AGENT_CATALOG_PATH` data directory. `setup_local.py` is
  intentionally unchanged, so a generated `.env.platform` leaves the variable unset and the legacy default
  applies. A configured account root that is not an existing directory fails closed in the credential and
  account-metadata lookup — the path that gate readiness (`credential_ready`), identity verification and every
  owner account action go through — so gate readiness reports `credential_ready: false` and owner
  configure/verify refuse with an error; the bare policy read stays fail-soft (`configured: false`).
  `agent_platform/apps/api/main.py` needed no change: it already routes through `platform.kaggle_gate` and
  `platform.accounts`, which share that one root. Changed: `kaggle_gate.py`, `apps/settings.py`,
  `apps/bootstrap.py`, `apps/cli/__main__.py` and `tests/test_accounts.py`; the account-root composition diff
  (the four composition files, excluding later test additions) hashes to
  `70080f9fc851dc9f335c7eb56593b71f94c72d1af610bf24bcdeacca930c9cfd`, and the later SDK-boundary fix diff
  hashes to `68b09f9125af1f79d31a1e95972c757a994125f7bc0e5dd816940cec5fec1431`.
- **Defect the live diagnostic exposed (evidence, not acceptance).** The single authorized isolated attempt
  (`run_f13357ad531b41348e057be24d3b1fb0`, idempotency key `m3-cancel-iyppxm-20261003-01`, run intent hash
  `db635f04bca00965c2a561d618dd7b8d49b9e1e3412a666be01561d3a0949c7b`) ended `SUBMISSION_UNCERTAIN` with
  `Provider launch outcome is ambiguous: deadlock detected by
  _ModuleLock('kagglesdk.kernels.services.kernels_api_service')`. This is a local software defect, not a
  provider outcome: the ordinary `KaggleSdkAccountClient.__init__` imported and initialized the vendor SDK in
  the coordinator parent even though every operation is routed to a spawned child, so concurrent coordinator
  threads raced the vendor package's first import, which CPython aborts as an import deadlock. Code-path
  evidence that no provider mutation was sent: `save_kernel` (the only mutating request) is
  `kaggle_notebook_env.py:376`, strictly after `launch_gate.authorize` at `:357`, which is the only writer of
  the one-use reservation; no reservation was written, and the submission job is quarantined
  (`state=failed`, `retry=False`, `queue.py:115-123`). The failure therefore occurred inside `submit()`
  before its vendor client construction returned — upstream of `identity()`, `authorize()` and `save_kernel`
  — so this frozen intent performed **zero upstream mutations** and could not have uploaded a notebook or
  started a session. That is a code-path argument, not a network capture: separately and outside this run's
  path, bounded read-only provider calls were made for identity verification and for the kernel lookup above.
  It produced no terminal `CANCELLED`, no stopped checkpoint and no remote logs/telemetry. A read-only kernel
  lookup returned HTTP 403, which is inconclusive and is not treated as proof of absence. The frozen run stays
  `SUBMISSION_UNCERTAIN` and was not forced terminal.
- **Software fix.** An ordinary (non-direct) client is now a pure request router: it validates its arguments,
  keeps `_http`/`_api`/`_raw_send` as `None` and imports no vendor module. Vendor client and session creation
  happens only on the direct path — the spawned request child, or the injected offline test seam. Credential
  isolation (explicit arguments, no ambient/environment authentication), the whole-operation deadline,
  response-size bound, owner guards, idempotent close and scrubbed child exceptions are unchanged. A focused
  probe showed a vendor-side limitation that this design avoids: several threads constructing *direct* clients
  in one process corrupt the vendor import graph, so the vendor SDK must stay single-threaded per process,
  which the child boundary already guarantees.
- **Regression evidence.** New tests assert that constructing and closing ordinary clients from concurrent
  threads in a cold interpreter makes no vendor import attempt (recorded through a `sys.addaudithook` import
  audit), loads no vendor module and opens no socket; that an operation routes exactly once to the bounded
  child with exact arguments and timeouts; and that a closed client cannot route again. The transport test now
  asserts the owning `trust_env=False` session on the direct path, which is where that session exists. The
  audit instrument was verified sensitive: on the direct path it does record vendor imports. Focused runs:
  `test_accounts.py` **52 passed, 1 skipped**; `test_m3_acceptance.py` + `test_architecture.py` **4 passed**;
  the final full platform suite `python -m pytest agent_platform/tests -q` **231 passed, 4 skipped, 1 warning
  in 272.58 seconds** (exit 0). The four skips are unchanged pre-existing environment skips, enumerated
  explicitly: optional W&B SDK contract test (`test_tracking.py:483`, W&B not installed), POSIX attempt
  process-group containment (`test_workbench.py:1336`, covered on Windows by Job Objects), and two Windows
  symlink-privilege fixtures (`test_backup.py:391`, `test_accounts.py:1089`, `WinError 1314`/`OSError`).
  `test_sessions.py` **OK (0 fail)** and `test_proxy_pool.py` **PASS** were both re-run after the lifecycle
  change.
- **Still OPEN.** M3 live cancellation terminal proof, stopped-checkpoint collection, remote log/output parity
  and measured upstream cancel + checkpoint + remote delta latency were not obtained, so those checklist items
  stay unchecked; nothing here is promoted from fixtures. Three separate counter facts must not be conflated:
  the historical isolated Kaggle smoke policy keeps `max_runs=1`, `used_runs=1`, `remaining_runs=0` and was
  only ever read; the new cancel policy in this diagnostic's isolated state has `max_runs=1`, `used_runs=0`,
  `remaining_runs=1` — no reservation was written — yet the frozen diagnostic intent may not be re-POSTed by
  instruction; and the product's own native CLI cumulative launch count is **11 actual launches with 0
  remaining allowance**, and no new native call was made. The historical isolated counter is *not* the
  product's native launch history.

**Latest account GUI checkpoint — 2026-10-02:**

- Account capability snapshots expose Kaggle launch as available only when the exact token identity
  is verified and the local one-run gate is ready. The API still validates the same gate before
  persisting launch intent. GUI states cover missing credentials, unverified/recheck identity,
  stale local registry, bounded quota/session snapshots and refresh job progress/errors. Active-list
  rows retain their `LISTED_ACTIVE` meaning; they do not become terminal evidence.
- `.\.venv\Scripts\python.exe -m pytest agent_platform/tests -q`: **150 passed, 2 skipped,
  1 warning in 142.37 seconds** on Windows. Skips are platform-specific; the warning is Starlette's
  httpx TestClient deprecation. The Windows collection fixture now supplies exact cookie/session
  evidence through a bounded-call fixture, and a CLI test now isolates ignored project config.
- `npm.cmd run build`: passed with TypeScript and Vite 8.3.1 / Node 24. Browser smoke with Microsoft
  Edge at 1440 px passed against temporary SQLite: local CPU run succeeded, account recovery state
  rendered, cached account refresh worked, Kaggle stayed disabled without a verified ready account,
  no horizontal overflow or page errors. No Kaggle request was made by the browser smoke.
- `test_sessions.py`: **30 assertions passed, 0 failed**. `test_proxy_pool.py`: passed.
  `git diff --check`: passed. The account rows used by browser validation were temporary SQLite
  fixtures; credential files and launch policy were not modified.

**Pinned Kaggle SDK guard and bounded save-failure provenance — 2026-10-03 (offline fixtures, temporary SQLite and one isolated project venv):**

- **Environment mismatch found, not proven causal.** `requirements-platform.txt` pins `kagglesdk==0.1.37` and `pytest>=8,<9`, while the global interpreter used for the earlier platform runs (`C:/Users/DELL/AppData/Local/Programs/Python/Python312/python.exe`) reports `kagglesdk 0.1.30` and `pytest 9.0.3`. The earlier `237 passed, 4 skipped` result is valid for that actual environment only and is not pinned-SDK acceptance. The mismatch is recorded as a real environment risk; it is **not** proven to be the cause of the ambiguous live `SAVE`, and no vendor call was made to test that hypothesis (the single unintended fixture-token identity request recorded below was a test-authoring mistake, not a hypothesis test). No global package was installed, upgraded or removed.
- **Isolated project environment.** A git-ignored project `.venv` (CPython 3.12.3, `.gitignore:4`) now holds exactly `requirements-platform.txt`: kagglesdk 0.1.37, pytest 8.4.2, fastapi 0.142.2, uvicorn 0.54.0, pydantic 2.13.5, httpx 0.28.1, mcp 1.30.0, requests 2.34.2, urllib3 2.8.0. `python -m pip check` reported `No broken requirements found.` (exit 0). The optional `wandb==0.30.0` extra was not installed, so that contract test remains a declared skip. The global interpreter still reports kagglesdk 0.1.30 / pytest 9.0.3, and every command below used the project venv.
- **Pinned-SDK guard inside the existing boundary.** `agent_platform/infrastructure/kaggle_sdk_client.py` now verifies the installed *distribution* version from local metadata only (`importlib.metadata`; the check never imports the vendor package) and refuses to build the two paths that own a real vendor transport — the ordinary request-routing client and its spawned request child — when the SDK is missing or mismatched. The refusal happens before any credential use, upstream request or launch-policy reservation, and it is one static, actionable message naming the pin and `requirements-platform.txt`. There is no environment override. The explicitly injected offline seam is exempt because it never reaches the vendor. Version text is echoed back only when it is at most 64 characters and matches a plain version shape; anything else is reported as `unreadable version metadata` rather than copied into logs, DB rows or GUI. No check and no vendor import was added to cached reads, to local default-off startup, or to `application`/`domain`/`ports` (no module there references the vendor SDK or this adapter).
- **Optional readiness placement skipped.** The pin was deliberately not added to any prepare/readiness projection: the operator-facing failure already happens at the boundary that cannot proceed, and adding a second copy would risk changing the offline/default-disabled package path. A future readiness field should read the same helper rather than restate the pin.
- **Bounded save-failure provenance.** The two known `_save_kernel` failure branches now raise a typed `KaggleSaveFailure(RuntimeError)` carrying only a fixed allowlisted category (`save_request_rejected` for an `error`/`invalid_*` response, `save_response_unverified` for a response without an exact ref and a positive version), the fixed stage name `save_kernel` and allowlisted field *names*. Values, upstream text, refs, notebook content, headers and arbitrary exception attributes are never carried: `_safe_failure` projects the bounded projection across the process boundary and `_in_child` rebuilds a deterministic message from it. Existing HTTP-status categories (401/403/404/429/5xx/`request_rejected`) and the generic `RuntimeError` fallback for unknown vendor exceptions are unchanged, as are the operation deadline, the redirect/byte bounds and the absence of any retry. Both ambiguous save outcomes stay quarantined exactly as before — `SUBMISSION_UNCERTAIN`, no blind retry, and no claim that the notebook is absent — and the new wording says only that no replay was attempted and that this exact attempt must be reconciled.
- **Regression evidence (project venv).** Four new tests cover: missing/mismatched/hostile distribution metadata refused for both the ordinary and the direct path in a cold interpreter with zero vendor imports, zero sockets and zero routed requests (while the injected seam still works), including an overlength numeric metadata value that must be reported as unreadable instead of echoed; an end-to-end `KaggleNotebookEnv.submit` refusal that occurs before `launch_gate.authorize`, so no policy reservation, no allowance release and no upstream request happen, backed by fail-hard guards at **both** the parent external transport (`requests.Session.send`) and the **real child-creation/spawn boundary** (`multiprocessing.get_context`), because on Windows a spawned child starts a fresh interpreter in which parent monkeypatches do not exist — the path the recorded incident actually took. The unbounded real router is captured before stubbing and probed once to prove the spawn guard intercepts it, that probe is reset so it is never counted as an attempt by the tested paths, and the test then asserts no real child spawn and no real request occurred while the same path routes its first request once the pin holds; allowlisted provenance for both categories, including forged category/smuggled field-name projections and a secret-bearing `RuntimeError` that must stay generic; and a missing SDK that does not block `Platform` startup or cached `/v1/accounts` reads. Focused runs on the final content: the four new tests **4 passed, 1 warning in 3.36 s** (exit 0) and `agent_platform/tests/test_accounts.py` **56 passed, 1 skipped, 1 warning in 27.56 s** (exit 0). The full suite `.venv` `python -m pytest agent_platform/tests -q -rs` **241 passed, 4 skipped, 1 warning in 289.64 s** (exit 0) is the tested production content: the only later change is the test-only spawn guard described here, and the production file SHA-256 below is unchanged from that run. An earlier focused snapshot of `test_accounts.py` + `test_m3_acceptance.py` + `test_architecture.py` **60 passed, 1 skipped, 1 warning in 24.03 s** (exit 0) was taken before that test-only guard. The four skips are the same pre-existing environment skips, enumerated explicitly: two Windows symlink-privilege fixtures (`test_accounts.py` symlink case at line 1297 in the full-suite snapshot and 1317 after the test-only insertion, `test_backup.py:391` `WinError 1314`), the optional exact-pinned W&B SDK contract (`test_tracking.py:483`, W&B not installed) and POSIX attempt process-group containment (`test_workbench.py:1336`, covered on Windows by Job Objects). The `test_accounts.py` skip is that same pre-existing symlink case whose line moved because tests were appended; no new skip was introduced. Legacy provider regressions in the same venv, on unchanged production content: `python test_sessions.py` **OK (0 fail)**, `python test_proxy_pool.py` **PASS**. No frontend file changed, so no React build was run.
- **One unintended outbound request during test authoring, retained.** The first version of the new submit-ordering test replaced the request router in the wrong module, so one real bounded identity introspection left the process with the fixture token `KGAT_fixture` and came back as HTTP 400 (`request_rejected`). No real credential, launch, mutation, policy reservation or submission was involved, and no frozen row or budget was touched. The test now replaces both request routers and additionally installs fail-hard guards on the parent external transport (`requests.Session.send`) and on real child creation (`multiprocessing.get_context`), each proven sensitive inside the test, so neither an accidental parent request nor a spawned child request can reach Kaggle; it then asserts zero routed requests and zero real child spawns; no further vendor request was made in any later run. This failed first version is recorded here rather than dropped.
- **Live state unchanged and not re-read for this checkpoint.** No process was started, restarted or stopped; no PID, frozen row, budget, policy or key was touched; the frozen live keys, policy, sessions and artifacts were not read, and no cancel, checkpoint, log or metric call was made; the product's native CLI cumulative launch count remains **11 with 0 remaining allowance**. The single unintended identity request described above is the only vendor request this checkpoint made, and it used a fixture token rather than any registered credential. For traceability, the live facts established by the earlier read-only review are: the new key `m3-cancel-sdkfix-iyppxm-20261003-01` / `run_bd6e36ba76824f46aefbfca9db7ba2a3` (intent hash `2e7a74561c84be698df2026aaa0d1209733db1e088f7bb0b19ce862ec33a985c`) reached authorize with exactly one policy reservation and then a scrubbed `RuntimeError` with no confirmed session, leaving v3 `SUBMISSION_UNCERTAIN`, execution `SUBMITTING`, `actual_ref` null and no version on failed job `5cb7e…` at attempt 1. That same policy now reads `max_runs=1`, `used_runs=1`, `remaining_runs=0` (policy file SHA-256 `e194f757a57d26d8066b43195b6e0edad42822564ef001635c74b8b2d334302e`), which **supersedes** the `used_runs=0 / remaining_runs=1` statement recorded earlier in this M3 section. The older key `m3-cancel-iyppxm-20261003-01` stays permanently frozen at v3 `SUBMISSION_UNCERTAIN` with 0 upstream mutations. Neither key may be POSTed again. Two short-alias/canonical web lookups returned 404 `LegacyGetKernelViewModel`, which is inconclusive about private absence: no exact session, cancel, checkpoint, remote metric or latency claim is derived from it.
- **Artifacts and tested source.** The tested source is based on `dc1baced1f018daa81f9dc3962bf5abd280e7f58`: `agent_platform/infrastructure/kaggle_sdk_client.py` SHA-256 `82eed008500df42f0e37855553dda419268ee30a88f56dea1569654aef26b636` (unchanged by the test-only spawn guard) and `agent_platform/tests/test_accounts.py` SHA-256 `6db410e0007c4e25d001fbe36adc1e62b87889c8dc70bfa001298c1d91715df4`, together with this documentation append (`agent_platform/docs/IMPLEMENTATION_PLAN.md`, 13 lines); the change set is 3 files, 333 insertions(+), 2 deletions(-) and `git diff --check` is clean. Private UTF-8 evidence logs outside the repository: `C:\Users\DELL\AppData\Local\Temp\m3-venv-20261003\` (`pip-install-platform.log`, `pip-check.txt`, `venv-versions.json`, `focused-corrected-tests-3.log`, `focused-accounts-final2.log`, `full-platform-venv-final.log` with the explicit captured exit code, `legacy-sessions-venv.log`, `legacy-proxy-pool-venv.log`).
- **Still OPEN.** M3 overall remains open. There is no live pinned-SDK acceptance run, no live cancellation terminal proof, no stopped-checkpoint collection, no remote log/output parity and no measured cancel/checkpoint/remote-delta latency, so those checklist items stay unchecked and nothing here is promoted from fixtures. Whether the 0.1.30 → 0.1.37 difference, or any other cause, explains the live ambiguous `SAVE` is unresolved and must not be assumed.

**Local workspace-account grant storage (CP1) and released-v3 backup/export compatibility — 2026-10-03 (offline fixtures, temporary SQLite only, one isolated project venv):**

- **Storage slice only; no authorization is enforced yet.** `agent_platform/ports/grants.py` declares a narrow four-method port (`grant`, `revoke`, `is_granted`, `list_grants`) that takes no role, permission or actor-scope parameter, and `agent_platform/infrastructure/persistence/grants.py` implements it over an explicitly supplied catalog path using the existing short-transaction helper. The catalog step is additive: `CATALOG_VERSION` moves from 3 to **4** and adds one `workspace_account_grants` table keyed by `(workspace_id, account_ref)` with a foreign key to `workspaces`, while `WORKSPACE_VERSION` stays **9**. A migrated catalog therefore starts with an **empty** grant table: no migration, membership change, workspace creation or reconciliation path writes a grant implicitly.
- **Latest permission state, not an audit log.** One row per workspace and canonical account reference carries `granted_by`, `granted_at`, `revoked_by` and `revoked_at`. A duplicate grant replays idempotently and keeps the original actor and timestamp, a revoke replays idempotently, and a regrant after revocation overwrites the previous metadata with the acting identity and time. This is deliberately a current-state permission record: it is **not** an append-only history, and no command-audit or trail claim is derived from it. Account references use the same canonical shape as the registered account keys (no wildcard, separator, absolute path, whitespace or leading dot), a rejected reference is never echoed into the error, the actor bound is a whole-identity 512 characters covering a 320-character login plus a 9-character service prefix, every ASCII control character including NUL and DEL is refused before any trimming, and no credential, token, budget, notebook reference or raw provider error is stored.
- **Released v3 archives stay verifiable and restorable without rewriting source or archive bytes.** `infrastructure/persistence/backup.py` accepts the explicitly known catalog versions `(3, 4)` through one strict gate that rejects booleans, strings, floats, older and newer values, and `persistence/markdown_export.py` reads that same set. A backup from a released v3 data directory records the version it actually archived (`catalog_schema_version: 3`), and the archived database must match its own manifest exactly, so a re-authored manifest or a mutated database is refused. Verification and Markdown export never write, migrate or rewrite the source or the archive. Restoring a v3 archive validates the original manifest, file hashes and real v3 schema first, copies into the existing staging directory, migrates **only that staged copy** to 4 with the application's own `migrate_catalog`, and re-runs the existing integrity, foreign-key, scrubbed-auth, inventory and path-rebasing checks before the atomic publication, so a v3 restore yields a v4 catalog with an empty grant table and no synthesized permissions. Restoring a current v4 archive preserves recorded grant state unchanged, and any failure keeps the destination unpublished while removing only its own stage through the existing checked cleanup. The supported rollback remains offline backup and restore of a whole data directory — there is no in-place downgrade, no dropped table and no cross-database atomicity claim.
- **Explicitly not implemented here.** Grant-based authorization for API routes, the GUI, CLI commands and job/run execution is the follow-up CP2 slice and is **not** implemented by this change: no route, service, bootstrap, frontend or command reads the grant table yet, so workspace account grants are **not** complete and M3 and M5 remain open. The launch path still requires the existing single-account Kaggle launch policy for every actor, and an account grant neither creates, resets nor bypasses a budget or allowance.
- **Live state unchanged and not read for this checkpoint.** No live or coordinator process was started, restarted or stopped (the test suite legitimately spawns its own bounded fixture processes); no PID, frozen row, budget, policy, credential, registered token, live database or native CLI state was read or written; no vendor SDK operation, provider request, submission, cancellation, checkpoint or log call was made. The frozen keys, the scrubbed launch policy (`max_runs=1`, `used_runs=1`, `remaining_runs=0`) and the product's native cumulative count (**11 launches, 0 remaining allowance**) are unchanged, and the earlier statements about them still stand.
- **Regression evidence (isolated project venv).** `.venv\Scripts\python.exe -m pytest agent_platform/tests -q -rs` on the final content: **284 passed, 4 skipped, 1 warning in 245.09 s (exit 0)**, with 288 tests collected against 245 on the same base without this change. The four skips are environment-only and enumerated: `test_accounts.py` and `test_backup.py` cannot create symlinks on this Windows host (`OSError` and `WinError 1314`), `test_tracking.py` requires the optional exact-pinned W&B SDK, and `test_workbench.py` covers POSIX process-group containment that this host verifies through Job Objects instead. Focused runs: the new grant suite together with `test_sqlite.py`, `test_architecture.py`, `test_accounts.py`, `test_backup.py` and `test_markdown_export.py` **126 passed, 2 skipped, 1 warning in 66.54 s (exit 0)**, and `test_backup.py` plus `test_markdown_export.py` plus the new suite **49 passed, 1 skipped in 27.26 s (exit 0)**. Environment receipt: CPython 3.12.3, kagglesdk 0.1.37, pytest 8.4.2, `python -m pip check` reported `No broken requirements found.` (exit 0). The v3 fixtures are real temporary SQLite catalogs built by local platform fixtures at the released v3 shape, so the archives carry real file hashes and a real v3 manifest rather than a declared version over a v4 database.
- **Artifacts and tested source.** The tested source is based on `4616023dea7d9caee17dcee5cb72bff6a4610e9c`: `agent_platform/ports/grants.py` SHA-256 `73d7311716380325d312de7d1ea179270b95e258eb5357a071815f078bf34dca`, `infrastructure/persistence/grants.py` `a94d854be64b25b0e2811607e1ec63ed1f2d5424679404278bbaabe23e45e671`, `infrastructure/persistence/schema.py` `e130b0a1a9276548e410c7060ed21202f8a098476d0bad669b161d0f57cd9545`, `infrastructure/persistence/backup.py` `c1d56067cb7e2265f75d518ea733f697678039202d0f15ab15c0070cd6e8c3f0`, `infrastructure/persistence/markdown_export.py` `7c6279a176a780711f60da6d928e8a6a090ef64b6da9432487cc07679e22145a`, `tests/test_workspace_account_grants.py` `a01b0bccf83b003d664976a11ebc4e11adee6252e35d05f9995767e08bacd825`, `tests/test_backup.py` `72006918435b099d9c59d43d7ed5508d65f0bfc4d35434682e78e0d6f33b6953`, `tests/test_markdown_export.py` `b7c2601d66dc24084d0e615a08e38e9602c187d00c7929aba6cc1eb0a93f442c` and `tests/test_accounts.py` `0cc4e4d3215f2f583e4323db6ee60ced1376c4b8d859af72e29a272158905b13`, whose previously hardcoded catalog version now follows `schema.CATALOG_VERSION`. Private UTF-8 evidence logs outside the repository: `C:\Users\DELL\AppData\Local\Temp\cp1-grants-20261003\` (`pip-install-platform.log`, `pip-check.txt`, `cp1-full-platform-suite.log`, `cp1-focused-final.log`, `cp1-compat-tests-2.log`, `cp1-grants-tests-2.log`, `cp1-accounts-before-fix.log`).
- **Still OPEN.** Independent CP1 storage and released-v3 backup/export compatibility are done; grant enforcement (CP2) is not implemented, so workspace account grants are not complete and M3 and M5 stay open. There is no live pinned-SDK acceptance run, no live cancellation terminal proof, no stopped-checkpoint collection and no measured cancel, checkpoint or remote-delta latency, so those items stay unchecked and nothing here is promoted from fixtures.

## M4 — research from a real request

- [ ] One Research coordinator: validated plan, code prepare/check, evidence-based analysis.
- [ ] AgentRuntime adapters for ACP/headless CLI/API; scope/capability/permission/timeout/session tests.
- [ ] Two different actual agent CLIs tested; member-local connector accepts only authorized jobs.
- [ ] Inject actual LLM/source/code tools via narrow contracts; separate checkout and diff/revision.
- [ ] Persist context/stage progress; safely resume after app restart.
- [ ] Pin baseline/data/evaluation/scope before launch.
- [ ] Owner policy: provider/accounts, token, run count, timeout, bounded repairs.
- [x] WAITING_USER records the missing G2 items/action; no provider success or metric is fabricated.
- [ ] Report records code/data/evaluation/launcher/metric/notes; comparability verdict required.
- [ ] Real ablation edits code, passes checks, runs within policy and produces measured report.
- [x] Processing-only request validates outputs without inventing a score.

**G2 manual:** owner selects model endpoint/credentials, budget/autonomy, baseline/data/evaluation.
LLM fixtures do not validate arbitrary ideas. G1 provider policy still applies.

G2 requires an owner decision before any agent session is started:

- Select an installed connector: Codex `codex exec`, Claude Code `claude -p`, Gemini CLI `gemini --acp`,
  or OpenCode `opencode acp`; alternatively select an HTTPS model API endpoint. `Get-Command
  codex,claude,gemini,opencode` found all four commands on the coordinator. Their `--help` output was
  inspected. Gemini advertises ACP; OpenCode exposes an ACP server command. A separate owner-approved
  Codex CLI ping used `gpt-6-luna` at `low` once in an empty temporary directory, with ephemeral/read-only
  settings and no tools. It exited 0 after 10.6 seconds and emitted `thread.started` through
  `turn.completed`, but its four-character final text was discarded by redaction and is unverified.
  Do not infer its content or treat it as research acceptance. That ping authorization is spent. A separate bounded propose-only Processing request was explicitly owner-authorized and used three actual CLI launches; it did not authorize another request or training. See the checkpoint below.
- Choose the exact CLI profile/model or API endpoint. API credentials must remain in an environment
  variable; provide only its variable name to the app. Never paste a token into a request, endpoint,
  workspace setting or report.
- Set a hard per-request limit (1–120 minutes), maximum repair count (0–3), and autonomy: `propose_only`
  or `bounded_repairs`. A future research job still needs explicit authorization and pins; this local
  implementation checkpoint did not launch the configured runtime.
- Pin a baseline experiment ID, dataset/version and content hash, and evaluation metric/split/scope.
  Processing-only work must list expected output artifacts and has no score field.

Owner discovery commands (safe; help only):

```powershell
Get-Command codex,claude,gemini,opencode
codex exec --help
claude --help
gemini --help
opencode acp --help
```

After deciding the policy inputs above, the owner must explicitly authorize the selected local profile
or API endpoint and provide the pinned baseline/data/evaluation. Do not run a CLI login as part of this
checkpoint. The Codex adapter is now wired as an opt-in local profile; its next live step still needs
fresh authorization for a research job. The prior ping does not grant it.

M4 local connector checkpoint, 2026-10-02 (not M4 acceptance):

- Added narrow `AgentRuntime` request/progress/result Protocol and bounded opt-in adapters. The Codex
  profile resolves only the installed native executable, stays disabled by default, and pins
  `gpt-6-luna` at `max` with default owner caps of 5 minutes and 0 repairs. Its argv uses `exec --json`,
  ephemeral mode, a read-only sandbox and `shell=False`; the bounded JSONL parser requires a clean
  completed turn and valid final schema. API/other headless adapters remain separate; ACP is an injected
  boundary, not a claimed live server integration.
- Research API requests now persist baseline/data/evaluation/task pins and a context SHA-256. Missing
  CLI/profile authorization, endpoint, budget/autonomy, data/evaluation or Processing output contract
  yields durable `WAITING_USER` with exact missing items/action. Request idempotency is stored in schema
  v7: same key/same intent returns the persisted request without scheduling, while changed text/profile/
  pins return `409 CONFLICT`. An atomic `PENDING` claim prevents duplicate starts; startup quarantines
  both pending and running requests to `WAITING_USER` without replay.
- An injected local fixture pipeline validated structured plan, request-owned proposed files, Python
  syntax, a hashed diff, and evidence report. It refuses metrics without measured run evidence;
  Processing contracts omit evaluation metrics and require expected output artifacts. Comparability
  remains `UNVERIFIED`. Adapter session IDs are persisted per role. Proposed files are stored below the
  platform research artifact root by request ID and are not applied to the project checkout.
- `python -m pytest agent_platform/tests/test_research.py -q`: **9 passed**, one upstream Starlette/
  httpx TestClient deprecation warning. This uses temporary SQLite and a loopback-only fake API plus
  fixture agents; it does not validate arbitrary prompts or live agent behavior.
- `python -m pytest agent_platform/tests/test_architecture.py -q`: **1 passed**.
- `python -m pytest agent_platform/tests/test_workbench.py -q -k
  'api_real_local_training_and_truthful_waiting_request'`: **1 passed**, one upstream warning.
- The Windows missing-workspace recovery test now stops the coordinator before simulating physical DB
  loss, so its deliberate unlink does not race the live workspace dispatcher. Three focused repeats:
  **1 passed each**.
  `python -m pytest agent_platform/tests -q`: **159 passed, 2 skipped, 1 warning in 129.45 s**. The
  skips are Windows symlink-creation unavailable and POSIX process-group containment (Windows Job
  Object coverage ran); the sole warning is Starlette's httpx TestClient deprecation. A prior full
  run exposed the test's live-dispatcher unlink race; after quiescing the app in the test setup, the
  full suite passed.
  Skips are platform-specific Windows exclusions; the sole warning is Starlette's httpx TestClient
  deprecation. One preceding run hit a transient Windows `PermissionError` in the existing
  busy-timeout/workspace-isolation test while deleting a SQLite file; that test passed alone and the
  repeated full suite passed. No platform test was skipped manually.
- `python test_sessions.py`: **30 assertions passed, 0 failed**; `python test_proxy_pool.py`: passed.
  `npm.cmd ci --include=optional`: passed, 26 packages installed, 0 vulnerabilities. React build passed
  (TypeScript + Vite 8.3.1, 184.10 kB JS / 19.20 kB CSS).
- Browser smoke passed at 1440 px with temporary SQLite and a local CPU run: SUCCEEDED, no page errors,
  no horizontal overflow. No provider or agent service was called. `git diff --check` passed after
  the final edits.
- No CLI login or research-stage agent session, provider request/provider-side cancellation, remote
  SAVE, paid compute or external training was performed for this checkpoint. One separate owner-approved
  no-tool Codex ping is recorded above; its final text is unverified and it did not test research
  behavior. The passing cancellation test used only an offline fixture.

Native Codex runtime follow-up, 2026-10-02 (local verification only):

- Added an opt-in `codex-local` profile that resolves only a native executable; disabled remains the
  default. The owner-approved profile is `gpt-6-luna` at `max`, with a 5-minute / 0-repair default cap.
  On Windows, resolution validates the official npm wrapper/package metadata and selects its native
  vendored binary, never the `.ps1`/`.cmd` shim. The installed `@openai/codex` 0.155.1 package resolved
  to its matching Win32 x64 native binary during a pure settings-resolution check; no CLI process or
  model call was started. Wrapper-only and missing-native fixtures stay unavailable. Request payloads
  cannot choose an executable or raise owner caps. Endpoint URL credentials/query secrets and
  credential-bearing request/pin values are rejected; valid dataset fields such as `tokenizer` remain
  intact. A partial budget missing `max_minutes` returns HTTP 400 with a validation message, not 500.
- Schema v7 migrates real temporary v6 workspace files while preserving existing request payloads and
  enforces unique non-null idempotency keys. Tests cover same-key replay, changed text/profile/pins as
  `409`, concurrent atomic request claims, and a fresh `Platform` restart that quarantines both
  `PENDING` and `RUNNING` requests without increasing runtime calls.
- `python -m pytest agent_platform/tests -q`: **166 passed, 2 skipped, 1 warning in 138.71 seconds**.
  The focused runtime/request/profile regression selection also passed: **5 passed, 10 deselected,
  1 warning**. This includes real-temp-SQLite migration/restart coverage and fixture-only runtime
  completion, idempotency, owner-cap and quarantine checks.
  The Windows skips are symlink creation and POSIX process-group containment; Windows Job Object
  coverage ran. The warning is Starlette's `TestClient`/httpx deprecation. All SQLite acceptance
  tests use temporary files. Runtime process tests monkeypatch the CLI; no installed Codex process,
  research agent, Kaggle provider or training job was started in this follow-up. The separate historical
  owner-approved ping used low effort; its final text was redacted/discarded and remains unverified.
- `npm.cmd ci --include=optional`: **26 packages added, 0 vulnerabilities**. `npm.cmd run build`:
  passed TypeScript and Vite 8.3.1 (184.76 kB JS / 19.20 kB CSS). `git diff --check` passed after
  the final edits.
- A separate headless Chromium check at 1440 px used an in-memory mocked API only. It verified the
  fixed `codex-local`/CLI request payload, 5-minute default, 0 repairs, `propose_only`, UUID
  idempotency header, visible disabled-runtime `WAITING_USER` feedback naming `gpt-6-luna` and
  `REASONING_EFFORT=max`, no request-supplied model/executable override, no console/page errors and no
  horizontal overflow. It did not refresh accounts, start a runtime, or contact a provider. The UI key
  is held in a page-memory ref and reused on a same-text network retry; it resets after success or a
  text edit and does not survive a page reload.

Remaining M4 acceptance boxes stay unchecked until G2 is supplied and the real selected CLI
adapter, authorized job, measured/processing report lifecycle and independent validation pass.

Native research output contract follow-up, 2026-10-03 (local verification only):

- Added shared typed Planner/Coder/Analyst output schemas and matching role instructions. Codex Coder
  uses a native `files` array of `{path, content}` objects because the generic file map is a dynamic
  object. Every object in the native schemas has `additionalProperties: false` and every property is
  required; no field is nullable. The native prompt describes the array wire form, then the adapter
  normalizes it to the existing `RuntimeResult.files` byte map. Planner/Analyst objects normalize to
  the existing `RuntimeResult.text` JSON contract. Unknown Codex roles retain the generic
  `{text, files}` response format; the generic `RuntimeRequest`, shared service prompt, and other
  runtime adapters are unchanged.
- ResearchService validates Planner/Analyst output against those contracts and persists only a safe
  diagnostic (role, stable code, whitelisted field path, and expected/actual type or JSON decode
  position) on malformed output. The temporary-SQLite API test covers invalid JSON, missing fields,
  wrong field types, and confirms model response text is not persisted in the diagnostic.
- `python -m pytest agent_platform/tests/test_research.py -q`: **18 passed, 1 warning in 8.49 s**.
- `python -m pytest agent_platform/tests -q`: **189 passed, 4 skipped, 1 warning in 152.06 s**.
  The warning is the existing Starlette/httpx TestClient deprecation. All added persistence checks use
  the test fixture's real temporary SQLite files. Runtime process coverage used a mocked CLI; no
  installed Codex process, model/provider request, Kaggle job, or training run was started.

Editable workload proposal contract follow-up, 2026-10-03 (local verification only):

- The protected generated-bundle loader opens root `workload.py`, requires callable `preflight` and `run`,
  then invokes each with one positional context object. Research Coder now returns that module and optional
  Python helpers under `source/`; static AST parsing requires module-level synchronous entrypoints that can
  accept the loader's call, checks Python syntax, and never imports or executes proposed code.
- Coder receives the pinned baseline/data/evaluation, exact expected output paths, `notebook_type` (`ETC`
  for processing), `official_score: false`, and the generated workload file/entrypoint contract. A missing
  module, unsupported path, syntax/encoding error, missing or unusable entrypoint, or empty diff fails the
  request with a bounded Coder diagnostic. Unknown roles and the generic runtime request/result interfaces
  remain unchanged.
- `python -m pytest agent_platform/tests/test_research.py -q`: **21 passed, 1 existing Starlette/httpx
  deprecation warning in 11.11 s**. Temporary-SQLite API/ResearchService checks cover a note-only proposal
  failing with `required_module_missing` and no diff/report, invalid syntax and entrypoint errors, and a valid
  three-role ETC proposal with non-empty `workload.py` diff, report, pinned outputs and unchanged run list.
- `python -m pytest agent_platform/tests -q`: **192 passed, 4 skipped, 1 existing warning in 171.12 s**;
  this includes the architecture import-boundary check. The skips remain skipped infrastructure coverage.
  The full suite ran before a final test-only refinement of the expected-output fixture; the focused research
  suite passed again after that refinement. No provider/model call, Kaggle run, GPU work, or training run was
  started. The Processing-only M4 acceptance item and overall M4 remain open pending a bounded live request.

Windows diff integrity, request-stage reconciliation, and ETC Processing runner-contract follow-up,
2026-10-03 (local repair; M4 remains open):

- The prior real owner-local request `req_35fcd5dd73434837bfeab408d6969630` consumed three actual
  Planner/Coder/Analyst CLI calls (eight actual calls cumulative across the gate history) and returned
  `SUCCEEDED`, but it did **not** pass M4 acceptance. Its persisted `proposed.diff` bytes hashed to
  `d878cc0c9c5f4a641f59c5b2bf9e03fbad4ac4b63e2f69ff6fac8404c9041cbe`, while the report recorded
  `c634ed6c39cc0195b7d650f42b88630f4508491b27f054c64e71b0b45f8b601e`; the mismatch came from
  Windows text-mode newline translation. The reviewed source also wrote beneath a second `output/`
  directory and returned absolute string paths instead of runner artifact objects. Its `agent` stage
  remained `RUNNING` after the request became terminal. Proposed source was not executed; no score or
  metrics were accepted, and the pinned baseline run list stayed unchanged. No further model calls were
  made in this repair checkpoint.
- Proposal diffs now normalize source newlines, encode UTF-8 once, persist those exact bytes, and derive
  the report SHA-256 from the same byte buffer. Research reports explicitly mark source validation as
  static syntax/AST only, with `source_executed: false` and `runtime_verified: false`; Markdown export
  carries that safe evidence through and states that the proposal was not executed or runtime-verified.
- Settled request transitions reconcile existing `RUNNING` stage rows to the corresponding existing
  stage state inside the same workspace transaction. Completed role calls record their own `SUCCEEDED`
  stage; confirmed permission waits remain `WAITING_USER`, and cancellation remains `CANCELLED`.
- Processing Coder prompts include the shared runner reference: exact context fields, `output_dir`
  already being bundle/output, temporary preflight context and required `passed` result, and the run
  result shape. The built-in trusted Processing workload is checked through the existing runner and
  result validator for empty measurements, the rows/synthetic payload, dataset/summary/report outputs,
  and paths `output/processed.csv`, `output/summary.json`, and `output/report.json`. Proposals remain
  structurally checked only; this is not runtime acceptance.
- Focused checks `python -m pytest agent_platform/tests/test_research.py agent_platform/tests/test_markdown_export.py agent_platform/tests/test_workbench.py::test_etc_subtypes_emit_distinct_pinned_output_contracts -q`:
  **28 passed, 1 existing Starlette/httpx deprecation warning in 14.93 s**.
- `python -m pytest agent_platform/tests/test_architecture.py -q`: **1 passed**.
  `python -m pytest agent_platform/tests -q`: **192 passed, 4 skipped, 1 existing warning in 163.86 s**.
  Skipped infrastructure coverage does not count as passing. No frontend files changed, and no provider,
  model, training, Kaggle, GPU or paid-compute work was started. Processing-only M4 acceptance and
  overall M4 remain unchecked.

### Bounded native propose-only Processing research acceptance (2026-10-03):

- The single owner-authorized request `req_025bb0f91ed8450eb0246c6c2d341789` completed `SUCCEEDED` in 117.36 seconds with all 14 stages successful. It used exactly three actual Codex CLI process launches (`gpt-6-luna`, MAX effort; Planner, Coder, Analyst), bringing the recorded cumulative total to 11 including the historical eight. No additional request or launch was made.
- The nonempty persisted `proposed.diff` SHA-256 `9d0ed3f42cd40199214854c0d684124f0667946d728f6f7da68c9f760f48eac8` matched the report hash. Static source inspection found `preflight(context)` and `run(context)`, with `context["output_dir"]` as the output directory and relative dataset/summary/report artifacts `processed.csv`, `summary.json`, and `report.json`. The proposed payload expression uses `rows=len(original)` and `synthetic=False`; measurements are `{}`.
- The pinned ETC Processing baseline actually measured inputs 1, 2, 3 to outputs 2, 4, 6. The proposal computes cumulative processed values 2, 6, 12, but it was not executed. The report records `comparability=UNVERIFIED`, static syntax/AST validation only, `source_executed=false`, `runtime_verified=false`, `metrics_available=false`, `measured_run_id=null`, and empty metrics. `official_score=false` is present in the request data specification, not as a report field; the report has no `official_score` or `evaluation` field. Request evaluation is null. At that proposal-only checkpoint, no new run had been created and the run count stayed at one. The proposal request passed; its execution result is recorded separately below, and its historical report remains propose-only.

### Owner-approved local ETC Processing execution acceptance (2026-10-03)

- The owner explicitly approved the already-persisted propose-only request through POST /v1/workspaces/{workspace_id}/requests/{request_id}/run with JSON {"confirm": true} and a required Idempotency-Key. Approval is owner-only and creates a separate durable local run; generating a proposal never launches it automatically. The accepted proposal bytes, dataset, baseline configuration, empty evaluation, Processing scope, and output schema are revalidated at approval and again when the queued run is prepared.
- Equivalent project-scoped operator command (use the repository venv and the coordinator's loopback API; no global CLI install):

      .\.venv\Scripts\python.exe -m agent_platform.apps.cli --project <repo-root> --api http://127.0.0.1:8780 --workspace <workspace-id> run accept-proposal <request-id> --idempotency-key <unique-key>

  Review the request first with request show <request-id>; after approval, inspect runs list, run show <run-id>, and run artifacts <run-id> through the same scoped CLI. The acceptance run used the owner API directly; the scoped CLI handler is covered by the platform CLI/API contract test.
- One API approval POST created run_c0261d1cc3bf419fa3ff332fb702df34; the real LocalNotebookEnv submit job job_77f7962332be4a3fbca76375dd97732f completed DONE at attempt 1. The run is SUCCEEDED, one run was added to the isolated workspace, no unrelated job was active, and the runner-reported duration was 0.047 seconds. The adapter does not persist a numeric OS process exit code; its exact completion receipt is SUCCEEDED.
- The CPU run had a 60-second cap, a 262,144-byte output cap, no dependencies, and a passing three-row preflight. It read the accepted raw CSV bytes (SHA-256 398691f9ae1cc7dd7f4b7807369311a057ce75d7ef55442350ab7fe46d69edbb) and produced rows (1,2,2), (2,4,6), (3,6,12) for value,doubled,cumulative_processed_value. Payload: rows=3, synthetic=false; measurements and evaluation are empty. This verifies Processing outputs, not a competition score.
- Source SHA-256 96ae3cb32364b27dea4bb27873e5008c20731d989c850704648243e9f1053652 matches the approved proposal module; proposal diff SHA-256 is 9d0ed3f42cd40199214854c0d684124f0667946d728f6f7da68c9f760f48eac8. Output artifact hashes: processed.csv 438a9d4f7b3f970dcd1c37167447c6be07d8eec0dd43fbc7f5a5383bf323cb1d; summary.json 07b78f92e785816733b09f02f4f2eefdfae428360e643b18460add8027be0ba4; report.json 0ccb54f17aaa0405e65a338150be9ee6e83dc7b5e58fdac8307331b22d9ee24b.
- The manifest data_sha256 is a composite identity of the declared inputs, while the raw CSV pin is recorded in manifest.inputs.files[0].sha256; the result matched the composite manifest identity and the raw run-input bytes matched the CSV SHA above. Result evidence records source_executed=true, runtime_verified=true, measured_run_id as this run, metrics_available=false, comparability=UNVERIFIED, and official_score=false. The original proposal report remains unchanged with source_executed=false and runtime_verified=false.
- The exact source catalog SHA-256 stayed 758eab874c6b89f74d37f6502dd77027557b66562fb438cdbd55833ad0927dce; the workspace DB stayed a03d612c01b2c26bf47270596afb999b64141a45528af9b2537d9b914d23d011; the 29-file, 185,752-byte source artifact tree stayed bba6f5cecc3d12bcf8dbb6914081fdae4c8e5d305f927b446f6cc3b5f5c72bfd. Before/after pairs matched exactly. No additional CLI/model launch occurred in this local execution phase; the recorded cumulative CLI total remains 11.
- The first local execution helper incorrectly compared the composite result.data_sha256 to the raw CSV hash; the run itself had already succeeded. That failed receipt was retained, and a separate read-only verification checked the composite result/manifest equality and the raw CSV pin independently. The numeric OS exit code was not inferred. Two prelaunch helper attempts and one read-only diagnostic error were also retained in the private gate history; no product pin was altered.
- Final platform suite: python -m pytest agent_platform/tests -q -rs — **222 passed, 4 skipped, 1 warning in 424.11 seconds**. The warning is the existing Starlette TestClient/httpx deprecation. An earlier full run was **221 passed, 4 skipped, 1 failed** in test_expired_submit_claim_never_crosses_local_launch_boundary; that run did not establish why the timing-based before_launch assertion failed. The test now expires the real temporary SQLite lease inside the run.starting callback and checks the STARTING state and no-launch boundary. Its deterministic parameter cases passed 4/4; cancellation/lost-claim cases passed 2/2. Legacy python test_sessions.py: **30 PASS**; python test_proxy_pool.py: **PASS**; git diff --check: **PASS**. No frontend changed, so no React build was run.
- This checks only the Processing output-validation item above. M4 overall, a real Training ablation, a second actual agent CLI, team-device access, wider Notion comments/notes/log sync, and aggregate M5 remain open.

## M5 — team and maintenance

- [ ] Shared Tailscale identity + owner/member/viewer/workspace/account grants, no owner fallback/actor spoof.
- [ ] Tailnet only app TCP 443, no broader grant; shared local execution owner-only until OS policy gate.
- [ ] Loopback-only bind, Host/Origin, missing/tagged-device identity cases tested.
- [ ] GUI/CLI on second member device record that member as launcher/comment author.
- [ ] Remove old OAuth/session/RBAC code after replacement auth passes.
- [ ] Health view for scheduler/job/account failures and freshness, redacted logs.
- [x] Backup actual DB + artifact manifest with workspace writes/jobs quiesced.
- [x] Integrity/hash checks, restore into clean directory, real restart acceptance.
- [x] Local Markdown export works; optional GitHub push remains unimplemented and requires separate authorization.
- [x] Local backend W&B history/summary/artifacts reader with cursor overlap/sparse metric/stale-cache tests; authorized real project/key acceptance remains open below.
- [x] Owner-facing GUI for cached W&B telemetry and explicit refresh; keep remote sync state separate from local run execution state.
- [x] Bounded live Notion run-mirror checkpoint: one owner-scoped collection and one verified existing ETC run page, with a repeated sync proving no duplicate. This does not complete the broader Notion data-source/comments/log integration or M5.
- [ ] Notion competition data source, same IDs/notes/comments/metadata and collapsed delta log batches.
- [ ] Durable sync versions/cursors, author mapping/conflicts, offline/restart and ambiguous write recovery.
- [ ] 429/plan/payload errors surfaced; Notion/W&B outage does not block execution/cancellation.
- [ ] Authorized real Notion/W&B integration checks after owner grants; no secret in browser/exports.
- [x] Operator docs: setup/start/stop, CLI watch/follow, policy, troubleshooting, backup/restore.

Local backup/restore operational checkpoint, 2026-10-04 (published `cc76d9154e990c757a68bd47a0358975216174ae`): on the `8be83fad` -> `9e08add0` chain (feature tree exactly `42bea3b`) plus that API fix, a real backup of a genuine smoke data directory restored into a new path left all 20 artifact files byte-identical and both databases `integrity_check=ok` with no foreign-key violations. The restored CPU-only policy came back disabled with its limits and its one spent reservation retained, and the restored coordinator answered all eight `/v1` probes HTTP 200. Re-configuring the public gate with the same verified account and pinned target keeps the runtime pin, so a raised cap is usable and the same cap stays spent (four real-bootstrap cases; the frozen 790/5 suite covers only the feature content).

Local Notion run-mirror backend checkpoint, 2026-10-03 (temporary SQLite and fake HTTP only):

- [x] Owner-only, default-off workspace binding and explicit durable initialize/sync jobs; existing scoped API and project CLI (`python -m agent_platform.apps.cli --workspace <id> notion status|configure|initialize|sync`). Any authorized workspace member can read cached status. Repeated status GETs use SQLite only: they construct no HTTP client, reread no token, and make zero transport calls.
- [x] Workspace schema v9 adds persisted binding revision, database/data-source IDs, stable collection marker, per-run page IDs/markers, desired and acknowledged snapshot versions/hashes, create intent/reconciliation state, and sync cursor. A real temporary-file v8→v9 migration retains existing run/job/event rows. A dedicated single Notion worker lane keeps HTTP away from local notebook submission and cancellation.
- [x] The run-only mirror reads saved run/spec snapshots: ID, name, state, notebook type, idea, launcher (`requested_by`), pins, actual persisted measurements, data scope/synthetic policy, and persisted ETA when present. Unknown values stay unknown; no score, author, or ETA is invented. Platform-owned Notion properties are `Name`, `AI Lab Run ID`, `AI Lab Create Marker`, `State`, `Notebook Type`, `Idea`, `Launcher`, `Pins`, `Measurements`, `Data Scope`, and `ETA seconds`. The `Notes` property, page body and other user-owned properties, and comments are excluded from writes; incoming notes/comments, author mapping/conflict handling, and delta-log batches remain open.
- [x] Collection and page CREATE intent commits before its external POST. Ambiguous create outcomes retain the intent and reconcile by stable marker. A zero-result run-marker query is not treated as proof of absence (including under eventual consistency): state becomes `WAITING_USER` with an explicit instruction to inspect Notion and only then use the confirmation flag; no blind duplicate retry occurs. Collection discovery walks the selected page's child blocks at `page_size=100`, at most 3 pages, and retrieves at most 10 title-matching child databases for exact parent and stable-marker checks. It declares absence only after `has_more=false`; a missing cursor, a remaining page after page 3, or more than 10 candidates is incomplete and fails closed without CREATE. Run-marker lookup reads at most one data-source page of 10; `has_more=true` also fails closed. These rules do not claim immediate visibility under provider eventual consistency. Only definite rejection clears the matching current binding/job intent. PATCH sends only the platform-owned properties. A subsequent GET must match every normalized platform-owned property before SQLite records the acknowledged snapshot; acknowledgement and `(created_at, run_id)` cursor advance share one transaction fenced by active job ID, lease token, and lease expiry. A newer local desired version remains pending and is revisited even when its run sorts behind the cursor.
- [x] Production transport uses Notion API version `2026-03-11`, a 3-second HTTPX per-operation timeout, a streamed decoded-response cap of 1 MiB, and one monotonic aggregate deadline per durable job: `min(50 seconds, remaining 60-second lease minus a 10-second finalization margin)`. Run batches contain at most 3 runs. Collection initialization is bounded to 15 requests (at most 3 child pages + 10 database detail reads + CREATE + verification); one sync batch is bounded to 15 requests (at most 5 per run × 3 runs). The per-operation timeout does not imply or substitute for a total job bound: the aggregate scope cancels a slow/dripping request body and stops later dispatch at the computed deadline. A short-lived async client is constructed only when the job lane issues an HTTP request; cached status reads remain SQLite-only. These are fixture/code bounds, not live-provider evidence. Official contracts: [list block children and pagination](https://developers.notion.com/reference/get-block-children), [create a database](https://developers.notion.com/reference/create-database), [query a data source](https://developers.notion.com/reference/query-a-data-source), [create a page](https://developers.notion.com/reference/post-page), [retrieve a page](https://developers.notion.com/reference/retrieve-a-page), [update a page](https://developers.notion.com/reference/patch-page), and [API versioning](https://developers.notion.com/reference/versioning).
- [x] `python -m pytest agent_platform/tests/test_sqlite.py -q`: **20 passed, 1 existing warning in 16.24 s**, including v8→v9 preservation. `python -m pytest agent_platform/tests/test_notion_mirror.py -q`: **10 passed, 1 warning in 8.76 s**. Focused migration/Notion/tracking validation: **12 passed, 1 warning in 10.36 s**. `python -m pytest agent_platform/tests/test_architecture.py -q`: **1 passed**. After two health-fixture scheduler races were isolated with test-only setup stops (no production scheduler change), `python -m pytest agent_platform/tests/test_health.py -q`: **4 passed, 1 warning in 2.58 s**.
- The two preceding full-suite attempts each had one test-only health failure: **203 passed, 4 skipped, 1 failed, 1 warning in 170.90 s**, then **203 passed, 4 skipped, 1 failed, 1 warning in 161.01 s**. The first was the health test's background account-refresh claim racing its manual claim; the second was an open scheduler SQLite handle racing deliberate missing-database unlink on Windows. With both fixture lifecycle stops, the original run-mirror slice passed `python -m pytest agent_platform/tests -q`: **204 passed, 4 skipped, 1 existing Starlette/httpx deprecation warning in 171.93 s**. During hardening, a focused run first had **30 passed, 2 failed, 1 warning in 27.21 s** (stale fixture omitted the lease token; 429 `Retry-After` lost case-insensitive lookup), then both exact regressions passed (**2 passed, 1 warning in 1.48 s**). The async deadline test exposed cancellation classification twice: one combined run **38 passed, 1 failed, 1 warning in 33.30 s**, and a later combined run **39 passed, 1 failed, 1 warning in 29.74 s**; in both, the delayed response was cancelled but HTTPX surfaced a timeout exception whose monotonic comparison was intermittent. The adapter now classifies using `asyncio.timeout(...).expired()`. The actual drip test then passed **5 of 5 independent runs** (1 test each: 1.42, 1.30, 1.72, 1.47, and 1.37 s). Malformed-page, parent pagination, complete no-match, incomplete no-create, phase-timeout and streamed-body-cap regressions passed **6 tests, 1 warning in 1.38 s**. Final combined `python -m pytest agent_platform/tests/test_notion_mirror.py agent_platform/tests/test_sqlite.py agent_platform/tests/test_architecture.py -q`: **40 passed, 1 warning in 26.98 s**. Final `python -m pytest agent_platform/tests -q`: **212 passed, 4 skipped, 1 existing Starlette/httpx deprecation warning in 171.80 s**. Skips remain skips, not acceptance passes.
- Dispatch-fix review checkpoint, 2026-10-03, based on published `3db6c9f605096b524ff1d86587152b8de89751f3`: the authorized isolated live attempt configured the owner binding and queued one initialize job, then the production worker raised `AttributeError` before entering the service because `Platform._process_notion_job` read missing `runtime.notion_transport` (`WorkspaceRuntime` exposes the already-composed adapter as `runtime.notion.transport`). Both observed live helper executions dispatched **0 Notion HTTP requests**; the initialized job's first claim expired without a collection create intent. One earlier zero-request helper receipt also records a mistaken singleton-row preflight; v9 correctly represents default OFF by an absent row, so that check was corrected without touching product data. Original source databases and artifacts remained unchanged. A one-line scope-routing fix and a real SQLite/claimed-job/fixture-scope regression are under review in the separate local `codex/notion-dispatch-fix` worktree; no live job was reclaimed after discovering the defect. Validation in that worktree: the new regression plus aggregate drip case **2 passed**; complete Notion module **20 passed, 1 warning in 15.46 s**; full platform suite **213 passed, 4 skipped, 1 existing warning in 215.22 s**. An earlier full Notion-module run was **19 passed, 1 failed, 1 warning in 17.15 s**: the 150 ms drip test observed retryable `NOTION_JOB_DEADLINE`; its wire events were not captured, so that the budget expired before CREATE dispatch is an inference. The fixture now allows 2 seconds for setup and delays each body chunk 3 seconds, while retaining the CREATE, cancellation and durable ambiguity assertions. Skips remain skips, not acceptance passes.
- At the end of this local/dispatch-fix checkpoint, review/publication and live Notion verification were still open. The local secret-marker test verified the configured token is absent from settings/API/health/CLI/SQLite/export output; no real credential or private response is included in test evidence.

Live Notion run-mirror acceptance checkpoint, 2026-10-03 (published source `b7f23d0ec5f516fd2904fef9b7f835ca9bd23eb2`):

- [x] Through the repaired production worker, initialized exactly one collection under the authorized workspace root and mirrored one already-persisted ETC `SUCCEEDED` run. The [collection](https://app.notion.com/p/eb6d47971106417cae8518ee932f63f1) and [run page](https://app.notion.com/p/Local-processing-diagnostic-3ee281b55ea081cd9216e80ae5601e5f) are publicly addressable Notion links; the run page is one actual local Processing diagnostic, not a fabricated model or competition result.
- The bounded attempt instrumented **7 production adapter request attempts**, not an independent socket-level/network count: initialize job `job_97749d0fb86a4213bb4ac77dd251a39d` attempt 2 made 3 requests and completed; sync job `job_1080fbd3017c446f9ee73089d961534c` attempt 1 made 3 and completed; repeat-sync job `job_3517f97051fc4a4a85eefbae3b6355d5` attempt 1 made 1 and completed. The sequence made one database CREATE and one run-page CREATE; the repeated sync read the same page and made no duplicate. All seven instrumented requests received parsed successful responses.
- Collection discovery read all 12 existing root children in one `page_size=100` request with `has_more=false`; the run-marker lookup returned no match with `has_more=false` before the run-page create. Both post-write page reads matched the normalized platform-owned snapshot. The snapshot read back the persisted identity, name, `SUCCEEDED` state, `ETC` notebook type, idea, launcher, pins, empty actual-measurements object, data scope, and persisted `ETA seconds=0`; the stored policy stated no official competition score. This ETA is the persisted source value, not a generated estimate. Only platform-owned properties were written; no Notes/body/comment write occurred, and no starter child block, permission, or sharing change was made.
- SQLite desired and acknowledged run version **4** and hash `1e1863d8e216721298c0920ac92827fd81f1c6352d68e579ce09eaf941e315f3` agree; sync requested and acknowledged version **2** agree. Ack/cursor advancement followed verified production readback in the fenced transaction. The final cursor is empty because completion of the full sweep clears it. Cached status API GETs and scoped CLI status added zero instrumented adapter calls. Original source catalog/workspace databases and source artifacts were fingerprinted unchanged; secret-absence assertions passed for isolated SQLite, intent/result, API, and CLI output. No private receipt path or credential is recorded here.
- The run-only live collection/write/readback/idempotency gate is verified. Still open: Notion competition data source and metadata, incoming notes/comments/body synchronization, author mapping and conflict handling, delta-log batches, broader outage/offline/team access, and operator documentation. G4 still calls for owner verification of applicable Notion data-source/comment grants before those checks. This checkpoint does not complete M5.

A separate bounded read-only comments-list probe on the existing run page returned HTTP 200, zero unresolved comments, and `has_more=false`. This demonstrates comment-list read capability for that integration only; it does not establish comment insertion, other comment operations, or teammate access. The broader Notion grants/integration gate and M5 overall remain open.

Local W&B cached-reader backend checkpoint, 2026-10-02 (temporary SQLite/fake transport only):

- Workspace schema v8 adds immutable per-run W&B bindings and per-workspace sync state, numeric summary/history, and paged artifact metadata cache. Refresh is an explicit owner-created durable job; normal reads are cache-only. A single tracking lane is separate from run submission/cancellation, stale leases are quarantined, and cache updates/cursors commit atomically only for the matching unexpired job lease.
- Cached GET projections return at most 500 newest history points, 1,000 summary values, and 100 artifact metadata rows with explicit window-truncation flags. Full cache rows and upstream cursors remain intact; the GUI checkpoint below pages the full locally cached history per metric.
- The optional `wandb==0.30.0` dependency is in `requirements-wandb.txt`. Disabled mode does not load it or launch a child. Explicit reads use a disposable SDK subprocess, fixed API endpoint, isolated config/cache/home, bounded page/row/output/deadline limits, and complete sparse history (`keys=None`); artifacts are metadata-only. No remote account or project was used for these checks.
- Focused validation: `python -m pytest agent_platform/tests/test_tracking.py agent_platform/tests/test_sqlite.py::test_workspace_v6_database_migrates_request_idempotency_on_temporary_file -q` — 10 passed, 1 optional-SDK skip, 1 Starlette/httpx deprecation warning.
- Bounded-read regression after projection limits: `python -m pytest agent_platform/tests/test_tracking.py -q` — 9 passed, 1 optional-SDK skip, 1 Starlette/httpx deprecation warning. API fixture retains all 1,002 summary, 505 history, and 103 artifact rows while returning bounded previews and flags; indexed query plans need no temporary sort and GET makes no reader call.
- Pinned SDK contract: isolated target containing exactly W&B 0.30.0; fake HistoryScan service API and fake artifact GraphQL transport; `PYTHONPATH=<isolated-target> python -m pytest agent_platform/tests/test_tracking.py::test_pinned_wandb_0300_private_scan_and_artifact_page_contract_without_network -q` — 1 passed, no login/network/Core startup.
- Legacy regressions: `python test_sessions.py` — OK (0 fail); `python test_proxy_pool.py` — PASS, fake transport only.
- Full platform validation after lease-fencing and bounded-read fixes: `python -m pytest agent_platform/tests -q` — 185 passed, 4 skipped, 1 Starlette/httpx deprecation warning (143.13s). Skips remain non-acceptance evidence; the pinned SDK contract is separately exercised in the isolated environment above.
- Still open: wider Notion/W&B offline and outage acceptance, and M5 overall.

Local W&B run-detail GUI checkpoint, 2026-10-02 (mocked API and temporary SQLite fixtures only):

- Workspace listing now carries each actor's server-derived membership role; the panel uses it only to hide owner controls. Server authorization remains authoritative for bind/refresh. Reader readiness is a cached, local configuration probe (`disabled`, credentials missing, SDK missing/version mismatch, or configured); `configured` does not assert a successful W&B connection.
- Run details show cached summary scalars, one selected metric chart, bounded artifact metadata, timestamps, safe failure/stale state, and separate local-preview truncation versus remote-history continuation. Per-metric cache history uses an exclusive `before_step` cursor with at most 500 rows; the panel requests 200 per page, and older/newer navigation does not append an unbounded series. ETC is labeled as observations and never renders a synthetic score.
- Binding is owner-only and immutable. Explicit refresh is owner-only, readiness-gated, shows the returned job ID/status immediately, then polls only that run's cached endpoint while queued/running. A denied 401/403/404 clears the selected snapshot/actions; transport/5xx errors retain same-selection last-good state. Workspace, run and metric generation guards discard delayed responses from old selections.
- Focused API/persistence suite: `python -m pytest agent_platform/tests/test_tracking.py -q` — **10 passed, 1 optional-SDK skip, 1 Starlette/httpx deprecation warning in 5.77s**. The separate earlier targeted API/readiness run was **2 passed, 1 warning**; the focused count above is the complete tracking test module, not an additional platform run.
- `npm.cmd ci` — **26 packages installed, 0 vulnerabilities**. Final `npm.cmd run build` after transport-error retention changes — passed TypeScript and Vite 8.3.1 (**206.95 kB JS / 23.57 kB CSS**).
- Temporary Playwright 1.59 Chromium smoke against the local Vite app at **1440×1000**, with every API request intercepted and all non-local destinations blocked: owner/member role, bound/unbound/disabled/configured/SDK-missing, refresh-job feedback and cached polling, access denial/retry, ETC empty-history state, finite single/constant/sparse charts, older/newer pages, delayed metric response, and delayed workspace-A response after switching to B. The late A marker never appeared in B. Additional deterministic transport-failure checks aborted a snapshot GET after a successful load and a history-page GET after a successful page load; each displayed an error while retaining the valid summary/chart or page, and explicit Retry recovered. A 403 still cleared unauthorized state. Layout measured 1440px document width, 495.45px panel, 230px summary and 300px artifact scroll bounds; zero non-local attempts, uncaught page errors, and unexpected console errors. Three intentional mocked 403 responses and three local `net::ERR_FAILED` messages corresponded to the explicit denial/transport tests. CUA had no available browser surfaces, so the existing local Playwright/Chromium installation provided the desktop-sized smoke; no package was added.
- Final platform validation: `python -m pytest agent_platform/tests -q` — **186 passed, 4 skipped, 1 Starlette/httpx deprecation warning in 137.04s**. Skips are the optional SDK contract in the base environment (separately passed against pinned W&B 0.30.0 in isolation), two Windows symlink-creation cases, and a POSIX-only process-group case (Windows Job Object coverage applies).
- [x] Bounded live W&B private-project/run reader acceptance (evidence below). Remote sync/outage acceptance beyond this read and M5 overall remain unchecked.
- Live read evidence, 2026-10-03 (Asia/Saigon): private entity jhinezeal123-uit project ailab-diagnostics (project ID UHJvamVjdDp2MTphaWxhYi1kaWFnbm9zdGljczpqaGluZXplYWwxMjMtdWl0; access read back PRIVATE), remote run localdiag20261003a1b2 (https://wandb.ai/jhinezeal123-uit/ailab-diagnostics/runs/localdiag20261003a1b2). Local ETC run run_30cd030bec434837b6c807169ea58b4a SUCCEEDED and processed pinned CSV inputs 1,2,3 into 2,4,6; report official_score=false; input/helper/output/report SHA-256 pins were recorded (398691f9…edbb / eeec8870…dbdd / dd6679af…d3f7 / 65e53fd8…f8fe3). Product owner binding plus refresh job 0133461be020400fba1b8358d1691db7 reached DONE, attempts=1; cached summary processed_value=6, history (0,2),(1,4),(2,6), artifact metadata size 236 bytes. Independent SDK lookup read remote state finished and artifact files processed.csv/report.json (2 files); cache does not expose remote run state or file count. Three cache-only snapshot/history GETs followed TrackingService.snapshot/history_page and left last_attempt_at/job attempts unchanged, so no new refresh was observed; this is not an HTTP request counter or runtime request cap. SDK subprocess/retries remained bounded by the hard process deadline. Broader sync/outage, Notion, team, research, Kaggle, and M5 gates remain open.

Local health projection checkpoint, 2026-10-02 (disposable temporary fixtures only):

- Added owner-only `GET /v1/workspaces/{workspace_id}/health`; the existing public `/health` and CLI status remain unchanged. The endpoint authorizes the owner before resolving the selected workspace database. Missing databases return the existing recovery conflict and are not recreated.
- Scheduler state distinguishes stopped/unavailable, never-ticked/unknown, healthy, stale, and degraded. It returns bounded timestamps, counts, and fixed failure categories without exception text. Workspace job counts query only the selected workspace and only state/count columns; unavailable storage fails instead of returning false zeroes. Local account health reads cached snapshots and bounded refresh history only; it never discovers files or refreshes accounts. Team mode reports that local account health is unavailable.
- Settings includes a read-only health panel with loading/retry/error states, last-good snapshot retention, visible-page polling, stale/unknown/degraded status, and links to Connections and Runs. Workspace identity and effect generation guards reject late responses after a workspace switch. Redacted log history remains unimplemented, so the combined health/log checklist above stays unchecked.
- `python -m pytest agent_platform/tests/test_health.py -q`: **4 passed**, with one existing Starlette `TestClient`/httpx deprecation warning. Cases cover deterministic scheduler unknown/failure/recovery/stale/stopped states, real temporary SQLite workspace isolation and cached-only account reads, owner/viewer authorization and missing-file non-recreation, plus memory queue state counts.
- `npm.cmd ci --include=optional`: **26 packages installed, 0 vulnerabilities**. `npm.cmd run build`: passed TypeScript and Vite 8.3.1 (**191.65 kB JS / 20.65 kB CSS**).
- Chromium desktop smoke against the built GUI and a mocked loopback API at 1440 x 1000: workspace A’s delayed health reply completed after switching to B but its 99 pending count never appeared; B showed 22 pending, stale coordinator/account status, retry guidance, and retained its last-good snapshot through a second mocked 503. Connections and Experiments/Runs navigation worked. Viewport/document/body widths were all 1440; zero uncaught page errors and two expected browser network-console messages from the mocked 503 responses. No real account, provider, or runtime calls were made.
- `python -m pytest agent_platform/tests -q`: **176 passed, 3 skipped, 1 warning in 176.97 seconds**.
  The warning is the existing Starlette `TestClient`/httpx deprecation. Skipped infrastructure
  cases are recorded as skips, not passes.

Local backup/restore checkpoint, 2026-10-02 (offline temporary files only):

- `python -m agent_platform.apps.backup` provides the explicit backup/restore entrypoint. It composes
  the filesystem/SQLite adapter in bootstrap and does not initialize `Platform` or start workers.
- Backups require the coordinator lock to be free and refuse pending/running account refreshes,
  workspace jobs, active runs, and research requests with their IDs/states. Source session/OAuth rows
  remain unchanged; copied rows are deleted with secure-delete and the copied catalog is vacuumed.
- The versioned directory manifest hashes the catalog, workspace databases, run artifacts, and
  request-owned research source/diff files. Restore verifies the manifest, exact file set, SQLite
  schema/integrity/foreign keys, request diff hash, and fresh destination before atomic install.
  Only validated local run-bundle references are rebased; run state, remote references, external
  handles, and code/data/evaluation hashes are preserved.
- Temporary-file tests cover multiple workspaces, account/session sanitization, active lock/job
  refusal, missing/tampered/unmanifested/traversal inputs, clean-destination refusal, report/artifact
  reads after restore, and a fresh `Platform` startup that makes no launch/provider-inspection calls.
  Windows symlink creation is unavailable on this host, so symlink behavior remains unverified here.
  No real coordinator, credentials, account refresh, provider, or external runtime was used.
- `python -m pytest agent_platform/tests/test_backup.py -q`: **3 passed, 1 skipped in 3.59 seconds**.
  Final `python -m pytest agent_platform/tests -q`: **169 passed, 3 skipped, 1 warning in
  141.34 seconds**. The warning is the existing Starlette `TestClient`/httpx deprecation.
  `git diff --check` passed. `python -m agent_platform.apps.backup --help` showed both offline actions; a
  missing-data-dir smoke returned the documented JSON error and a nonzero exit without creating a
  destination. The frontend and provider lifecycle were unchanged, so no UI build or legacy provider
  regression run was needed.

Local Markdown report export checkpoint, 2026-10-02 (temporary SQLite fixtures only):

- `python -m agent_platform.apps.export_report --data-dir <coordinator> --workspace-id <ws-id> --destination <new-directory>` exports one workspace; `--include-logs` is opt-in. The application service, SQLite/filesystem adapter, and pure Markdown renderer are composed in bootstrap without constructing `Platform` or starting workers.
- The catalog and workspace are read in separate query-only SQLite transactions, so the report states its export time and does not claim a cross-database atomic snapshot. The destination must be new, outside the coordinator data directory, and under an existing parent.
- The output contains safe history/pin projections and `report.md` only. It emits local file links only after path containment, regular-file, and hash checks; missing, unsafe, changing, or mismatched evidence is marked unverified. Evidence is not copied and links are coordinator-local. Logs are omitted by default, and sensitive text is redacted.
- Temporary-file coverage exercises workspace isolation, an acquired coordinator lock, preserved nonterminal run states, Training metrics and ETC observations, request stages/diff, artifact hashes, missing/traversal/hash-mismatch references, notes/comments/log escaping and redaction, auth-table source rows unchanged, and CLI help/success/error behavior. No runtime/provider/account call or external publication was used.
- `python -m pytest agent_platform/tests/test_markdown_export.py -q`: **3 passed in 1.34 seconds**. `python -m agent_platform.apps.export_report --help` passed. `git diff --check` passed.
- Final `python -m pytest agent_platform/tests -q`: **172 passed, 3 skipped, 1 warning in 141.34 seconds**. Existing skips are two Windows symlink-creation cases and one POSIX-only process-group test. The warning is the existing Starlette `TestClient`/httpx deprecation. Frontend and provider lifecycle were unchanged; no frontend build or legacy provider regression was needed.

Local Notion run-mirror GUI checkpoint, 2026-10-03 (temporary SQLite and fake HTTP only; operator note in `docs/NOTION_RUN_MIRROR.md`):

- The run inspector exposes the durable run mirror as a cached, member-readable panel backed by one member-scoped `GET /v1/workspaces/{id}/runs/{id}/notion` that returns only already-persisted columns: page and collection links, `state`, `create_state`, desired and acknowledged revision, binding version and last-acknowledged time. The read builds no transport, re-reads no environment or credentials, runs no discovery and writes nothing; a run that does not belong to the workspace is a 404 and is never disclosed.
- Authorization is split: members and viewers receive cached state and zero write controls, while binding, initialize, sync and the uncertain-create confirmation stay owner-only on the server rather than merely hidden in the UI.
- The owner call to action is labelled **Sync workspace runs**, because `POST .../notion/sync` queues a whole-workspace `notion.runs.sync` job. The panel states that scope and names the selected run only where an ambiguous page create needs an explicit absent-run confirmation. No run-specific sync API was added.
- The panel shows the current local revision beside the acknowledged revision and labels a mirror that trails its run, so a stale page is not presented as current. Revision dirtiness is now computed separately from the reported state: a failed or in-flight sync normally leaves desired ahead of acknowledged, so dirtiness can no longer mask a stored `ERROR`, `WAITING_USER` or `RUNNING` outcome, and only a settled snapshot is re-labelled `PENDING`.
- OFF, error, uncertain and stale-binding states are reported honestly. OFF says only that no new sync will be queued and that a page mirrored while a binding was enabled may still exist in Notion, instead of claiming nothing was ever sent. Page links are rendered only from a validated UUID handle and only for `https:` on `notion.so`/`notion.com`; an unvalidated handle yields no link at all.
- Focused backend suite: `python -m pytest agent_platform/tests/test_notion_mirror.py -q` — **26 passed, 1 existing warning**. Four cases drive real service paths on temporary SQLite (a real `fail_run` readback mismatch, a real duplicate-run-page `WAITING_USER`, a real claimed job parked at `CREATE_INTENT`) plus the cached member read route with a stale acknowledgement; each also asserts that reading cached state makes no vendor call. Reverting only the precedence fix fails all four and restoring it passes them again.
- Desktop 1440 QA: `python -m agent_platform.tests.notion_ui_smoke` — **PASS, exit 0** across eight named states (off, synced, owner-write-refused, pending, error, stale-binding, uncertain, member), with `horizontal_overflow=false`, no page errors and every non-loopback request blocked. React build passed TypeScript and Vite 8 (**218.45 kB JS / 25.96 kB CSS**).
- Combined-tree integration, 2026-10-03: the GUI slice was committed as its own eleven-path commit and rebased onto published main `f3fd7e9767430d81a3599b187da4e3322a7a1e84` with no conflicts. All eleven blobs are byte-identical before and after the rebase, so the frontend build and 1440 QA above remain valid without re-running. `agent_platform/apps/api/main.py` stays additive: six lines, the cached read route only.
- First combined full-suite run at `cd58c1d` produced **236 passed, 4 skipped, 1 failed in 258.10 s**: `test_accounts.py::test_kaggle_sdk_hard_deadline_interrupts_slow_headers_and_body` exceeded its 4-second whole-operation deadline on the fast positive control, and the same test passed in isolation. Treat that as an inference about scheduling pressure, not a proven cause; the test was not modified in this slice.
- M3's fixture-only fix (`tests/test_accounts.py`, +4/−1, no production change; the fast positive control now uses the 20 s production cap) was cherry-picked as `9004ace` with an identical patch id. Final combined run at `9004ace` (tree `c4c0360c`): **237 passed, 4 skipped, 1 warning in 251.54 s, exit 0**. Skips are unchanged and are not acceptance evidence: two Windows symlink cases, the optional exact-pinned W&B SDK contract, and the POSIX process-group case that Windows covers with Job Objects.
- Still open: M3 live cancel, checkpoint and log-latency acceptance, and M4/M5 overall, team-device access, Notion comment writes and the wider Notion delta logs. No token, live page identifier or workspace identifier is hardcoded in production code.

Local Tailscale shared-identity access checkpoint, 2026-10-03 (server-side slice, temporary SQLite catalogs and an injected ASGI transport only; uncommitted rebuild on published main):

- **Slice scope (server-side only, no frontend change).** `AGENT_AUTH_MODE=tailscale` derives the actor `tailscale:<login>` from exactly one verified `Tailscale-User-Login` header, with no local-owner fallback: absent identity is 401, non-allowlisted 403, Funnel 403, duplicate/malformed/overlong identity and any unexpected, malformed or duplicated `Host`/`Origin` are 400 and a foreign write `Origin` is 403. The transport gate requires the real loopback socket peer and a strict `Host` audience (`dns-name` or `dns-name:port`, decimal `1..65535`; `:0443`, `:+443`, `:` and multi-colon authorities never degrade to the implicit 443), and only the local Serve proxy socket may speak for the coordinator. Coordinator ownership (`AGENT_TAILSCALE_OWNER_LOGIN`) is separate from workspace role and never follows membership or the allowlist. Until per-workspace grants are wired, every path that spends a globally configured private resource (global Kaggle account inventory/discovery/refresh, run launch and resume for `local` **and** `kaggle`, proposal approval, local agent CLI selection, workspace config/experiment code selection, Notion configure/initialize/sync, W&B tracking bind/refresh) is restricted to the configured coordinator owner *in addition to* any workspace-owner check, and the guard runs before any launch-policy lookup, provider call, run row, job row or launch intent. Members keep idea requests, comments, notes, scoped reads and cancelling their own runs; viewers stay read-only. The offline `workspace add-owner --login --confirm` association runs only in local mode, is additive and idempotent, refuses an existing non-owner membership and never rewrites `created_by`, historical launchers or account references. Spaces are now coordinator-managed: in shared mode only the coordinator owner may create a workspace or re-run provisioning, provisioning additionally requires an existing workspace-owner membership, a non-member gets the same generic not-found answer as an unknown identifier, and there is no owner promotion or transfer path. `AGENT_PUBLIC_URL` is validated raw (controls/whitespace before parsing, exactly one trailing slash tolerated, two or more refused) and stored canonically with the default HTTPS port omitted, so the CORS allow-list, the write-`Origin` check and the browser's own default-port serialisation agree.
- **Base and reconciliation.** The uncommitted slice was rebuilt on published `ce5c1f087959c4b1a9d64a03559c4d92c9fd769c` by fast-forward from `4616023dea7d9caee17dcee5cb72bff6a4610e9c` (HEAD was already an ancestor, so there was no rebase conflict and no overlap: ce5 touches `schema.py`, `grants.py` ×2, `backup.py`, `markdown_export.py` and four test files, none of them in this slice). All nine slice files were byte-identical before and after the move, verified against a SHA-256 manifest in the private backup `C:\Users\DELL\.codex\worktrees\tailscale-access\ts-backup-20261003-165258-pre-ce5-ts-slice` (the earlier `ts-backup-20261003-154935` was left untouched). ce5's catalog schema 4 (`CATALOG_VERSION=4`, `SUPPORTED_CATALOG_VERSIONS=(3, 4)`, additive `workspace_account_grants`), its released-v3 backup/export compatibility and its grant suite are preserved unchanged, no migration was dropped, and `catalog.add_owner_membership` remains additive.
- **Two corrections made in this pass.** (1) `canonical_https_origin` now normalises the default HTTPS port away (`https://host:443` is accepted on input and stored as `https://host`, a non-default port such as `:8443` is retained) and `Settings.from_env` validates the **raw** value in tailscale mode instead of pre-stripping `/`, which previously accepted `https://host////` as a bare origin, while a directly constructed `Settings` must already be canonical and fails fast otherwise; the resulting agreement is proven end to end through the API, where `AGENT_PUBLIC_URL` written as `https://pc.tailnet.ts.net:443` accepts the browser-serialised `Origin: https://pc.tailnet.ts.net` on `POST /v1/workspaces` (**201**) and refuses a foreign origin (**403**). (2) Shared-mode workspace creation and provisioning were added to the coordinator-owner restriction described above, with the operator doc updated to say that the coordinator creates spaces and that the current member launch limitation lasts until CP2 wiring.
- **Verification boundary: injected ASGI branch, not a real Serve identity.** Every shared-mode case drives the verified identity branch through an injected ASGI transport (a `TestClient` and hand-built request scopes carrying the identity headers) and never through a real Tailscale Serve proxy, a real daemon-issued identity or a second device. The Header-injection behaviour below therefore rests on the cited upstream source and the trust-localhost assumption, whose dependency on **G5** remains stated in the operator doc and unverified in production.
- **Prior hang: not a pass, cause unexplained.** The earlier worker's pytest job that hung for ~31 minutes produced **no** log and **no** traceback because its abandoned harness buffered `stdout=subprocess.PIPE` and wrote the log only after exit; that job is **NOT** a pass and no cause was established (SDK versus CPU versus another node remains unproven). With a streamed harness (log opened before launch, `-u`, per-test `faulthandler_timeout=20` plus a repeating stack dumper, whole-job deadline 180 s), the entire `test_workbench.py` module then ran once: **71 passed, 1 skipped, 1 warning in 159.45 s (exit 0)**, deadline not exceeded, no kill, protected preview/API PIDs untouched. The hang did **not** reproduce at module scope; its cause is still unexplained and no production threading or deadline was changed on a guess. The skip is the POSIX process-group case that this host verifies through Job Objects; **skips are not passes**.
- **Regression evidence (isolated project venv, no global package change).** Focused `test_tailscale_access.py`: **27 passed, 1 warning in 20.65 s (exit 0)** — the 24 pre-existing cases plus three new explicit ones (raw-then-normalised `AGENT_PUBLIC_URL` env cases including `:443`, a single slash, multiple slashes, CRLF/TAB/whitespace and port spellings, with the browser-serialised `Origin` accepted under an explicit `:443` configuration and a foreign origin refused; coordinator-owner-only space creation with no row or file written for member/viewer/unknown and a real temporary SQLite space for the owner; provisioning requiring coordinator ownership *and* an existing workspace-owner membership without disclosing another workspace). Affected `test_api.py` + `test_architecture.py` + `test_health.py`: **11 passed, 1 warning in 7.56 s (exit 0)**. Full platform suite `agent_platform/tests` (once, streamed): **311 passed, 4 skipped, 1 warning in 281.38 s (exit 0)**, i.e. 315 collected against ce5's 288 (the 24-case shared-identity module plus the 3 new cases). The four skips are unchanged and are not acceptance evidence: two Windows symlink-creation cases, the optional exact-pinned W&B SDK contract, and the POSIX process-group case. Environment receipt: CPython 3.12.3, kagglesdk 0.1.37, pytest 8.4.2, `python -m pip check` → `No broken requirements found.` (exit 0). `git diff --check` is clean. The frontend was not rebuilt because no frontend source changed, and the provider lifecycle was not touched, so no legacy provider regression was required.
- **Tested source, hashed as published.** SHA-256 of the Git-normalized LF blob content that this commit publishes (the local checkout materialises the seven pre-existing files with CRLF, so hashing that working copy gives different bytes for the same content; the private run receipts recorded the then-current CRLF checkout): `agent_platform/apps/settings.py` `74e5e1c7dc776bc498829cbe2c9956e580a63e0c42e3cec05a360b42a17ce370`, `apps/api/main.py` `513f00925527382fc7ee4b78e555b54b3923aceb8e8607ebb19fe206c04d7627`, `apps/api/auth.py` `ee5ede3d856a65a152338a5467297332b31dd3c8dbf6378b80cb24ba477ad0cd`, `apps/bootstrap.py` `20c86827b9d7f2a6552abc54f174c079ab7349bd86242802c4d637bbd5d16e5f`, `apps/cli/__main__.py` `d4b6b574a12f1f888e73a01a5c0f0609e0748c50a66d7c506546f8f348ce483a`, `infrastructure/persistence/catalog.py` `3ad8b14301f509f3d1dfae82866f8f2b18d28dfef2da6c3a813c932ba958e81b`, `application/research_service.py` `40fe62bb784992f8e00012c5fe7155e31f42d3ee11c0f3fb9a286042765e5487`, `tests/test_tailscale_access.py` `aed6076705a7c8371904245de1ff60ed68b1196428a89c871510da440070edd8` and `docs/TAILSCALE_ACCESS.md` `c553646cd290b5bd9a889415bd7ff6ab7c4dbef1e30dc802aacb8812cb396bd0`, together with this documentation append; the published change set is **10 paths** — the seven modified files hashed above, this documentation append and the two new files — and the final measured Git state against `ce5c1f0` is 10 staged paths adding 1475 lines and deleting 21 (`git diff --cached --numstat`: settings `+134/−4`, main `+68/−10`, auth `+138/−6`, cli `+35`, catalog `+29`, bootstrap `+4`, research_service `+5/−1`, plan `+12`, operator doc `+246`, tests `+804`), with `git diff --check` clean and everything else untouched. The change set is commit-ready, and the commit hash is recorded in the tracking-issue readback after publication rather than self-referenced here. Ignored private evidence lives inside this worktree and is excluded from Git: `.runtime/tailscale-slice/` (`workbench-module_20261003T095321Z.txt` with its `_stacks.txt`, `ts-focused_20261003T095741Z.txt`, `affected_20261003T095814Z.txt`, `full-suite_20261003T095845Z.txt` with its `_stacks.txt`, each with a JSON receipt carrying exit code, elapsed time and SHA-256).
- **Live state unchanged and not read for this checkpoint.** No Serve, Funnel, ACL, invite, SSH or GitHub OAuth change was made; no coordinator or protected process was started, restarted, exposed or stopped (the suite legitimately spawns its own bounded fixture processes); no **live** external provider or model call, live credential, submission, cancellation, new key, budget reset or paid service was used. SDK contract cases in the suite drive local mock transports and injected fakes only; they are not live provider operations. No secret or credential file was read or printed, and the worktree contains no `.env`, account registry or token file at all. The frozen keys, the scrubbed launch policy (`max_runs=1`, `used_runs=1`, `remaining_runs=0`) and the product's native cumulative count (**11 launches, 0 remaining allowance**) are unchanged. The live ambiguous `SAVE` remains unresolved and must not be assumed.
- **Still OPEN.** Grant storage is **not** enforcement: catalog schema 4 holds the additive table but no grant API, no authorization read and no GUI wiring exist, so the temporary coordinator-owner restriction still applies and member remote-account grants must not be described as finished. Serve is **OFF**; live identity, two-device and CLI parity are unverified; G5 (owner-only OS isolation before running member code) and the other manual gates remain open; M3 and M5 overall remain open and their checkboxes are unchanged.

**G3 manual:** owner/team install/login Tailscale, enable Serve/HTTPS, choose member logins and verify
free-plan eligibility. Gate blocks remote validation, not local runner work.
**G4 manual:** Notion integration/data source/comment grants, W&B key/project/storage policy,
installed agent CLI profiles/login. Owner confirmed paid/education Notion, verify actual space at setup.
**G5 manual:** restricted Windows user/filesystem policy before running other members' code on coordinator;
paid destination/rental cap before any migration that costs money. GitHub push grant if desired.

## Optional expansion after baseline

- [ ] SSH only when a real team host/access exists.
- [ ] Colab manual import/export first; unattended access only after supported access/terms verified.
- [ ] Vast only with explicit budget/rental authorization; validate outputs before teardown.
- [ ] Automatic resume chain between verified NotebookEnv targets: durable checkpoint, verified source stop,
      compatibility/resume preflight, fixed account per attempt, budget and rollback window displayed.
- [ ] Sweeps/historical ETA only for selected objective/resource limits and comparable workloads.
- [ ] Further integration features/live transport upgrades only for measured need.

No empty adapters, generic workflow framework/ResourceProvisioner/broker/outbox for speculative expansion.

## Validation and evidence

Code slices record exact command, pass/fail/skip counts and observed behavior.
Platform: `python -m pytest agent_platform/tests -q`.
Provider change: also `python test_sessions.py` and `python test_proxy_pool.py`.
Frontend: build React and browser smoke. CLI: actual CLI → API → temporary SQLite tests.
Temporary DB files are mandatory; skips/memory fixtures are not passing persistence tests.

M1 and M2 are implemented and locally verified: durable SQLite/app lifecycle, the desktop workbench,
scoped CLI and declared local CPU notebook recipes. M3 real Kaggle/provider execution, M4 autonomous
research agents and M5 live team/shared-access setup remain incomplete. No external provider success,
autonomous agent execution or real team OAuth acceptance is claimed.

Desktop UI redesign evidence, 2026-09-30:

- Scope: standalone proposal prototype only, desktop at the owner's request. Graphite/mint design,
  local Geist fonts/Primer controls/Phosphor icons, compact chart/inspector/run list, integrated accounts
  and consistent request/detail drawers. The two active rows fit the 1366 x 900 viewport.
- Subagent: `python .runtime/design-v2/check_desktop_polish.py`: **70 assertions passed**, 0 failed.
  Visual geometry, typography, both themes, accounts and drawers checked at 1366 x 900 and 1440 x 1000.
- Independent parent: `python .runtime/design-v2/check_workbench.py`: **92 checks passed**, 0 failed,
  no browser script errors, failed assets or external HTTP calls. Includes navigation, metric switching,
  scope comparison guard, correct history details, Training/ETC request/run contracts, run-scoped
  comments, text-safe rendering, collapsed/append-only delta logs, keyboard/focus/reduced motion,
  request/account/backup pending feedback and explicit preview results. Desktop overflow/chart/select
  checks at 1280/1366/1440/1920 px; both active rows visible before scrolling at 1366/1440 px.
- `python .runtime/design-v2/check_contrast.py`: **8 desktop view/theme states passed**, no measured
  direct-text contrast below 4.5:1. Minimum observed ratio 5.12:1. Checks main, request, resources and
  compare in both themes; this does not replace manual accessibility review.
- `python .runtime/design-v2/audit_performance.py`: Lighthouse 13.5.0 on a short-lived loopback HTTP
  server with Edge, desktop 1366 x 900: **Performance 98 / Accessibility 100 / Best Practices 100**.
  Final sample FCP 0.6s, LCP 0.8s, TBT 80ms, CLS 0.041, Speed Index 1.3s; no failed binary audits.
  An initial CLI launch timed out and is not a pass. The verified rerun used an explicitly owned Edge
  CDP session with automatic cleanup. These are lab results, not field INP or Kaggle/backend latency.
- `node --check agent_platform/docs/design/workbench.js`: passed. `git diff --check`: passed.
  Desktop, resources, auth-error, request, detail and light-theme screenshots independently inspected.
  Committed desktop/resources previews were regenerated from the verified final state.
- Exact state/check evidence: [VERIFICATION.json](design/VERIFICATION.json). Design rationale:
  [DESIGN_REVIEW.md](design/DESIGN_REVIEW.md); asset versions/licenses: [VENDOR_NOTICE.md](design/VENDOR_NOTICE.md).
  Scratch browser helpers are local to the current worktree. No global package, persistent preview
  server, production React/provider/backend change or external run was introduced. Platform/legacy
  suites and the React build were not rerun for this standalone prototype slice.

Revision 4 first-prototype evidence, 2026-09-30, superseded by the desktop redesign above:

- `python .runtime/design/check_prototype.py`: **37 checks passed** in Edge headless on the standalone
  HTML prototype. Includes Training/ETC fields, default preflight, immediate pending/resolve feedback,
  collapsed logs/demo delta, plain-text comment handling, keyboard/focus, light/dark and no document
  overflow at 320/390/768/1024/1440 px. No browser script errors or external network requests.
- Visual review: desktop, resources, request/run drawers, dark and mobile screenshots inspected.
  Committed desktop/resources previews in docs/design use explicit illustrative data.
- `git diff --check`: passed. No runtime/provider/React application changes in this revision;
  existing platform/legacy suites and React build were not rerun for this docs/prototype slice.
- KRun source inspected at `dc11a462152808e3e139c5f704b2bdb466835f5f`; no global installation
  or Kaggle submission. Agent CLI compatibility, live Notion/W&B/Tailscale and Kaggle latency remain
  unchecked until their actual adapters and human setup are available.

Historical revision 1 evidence, 2026-09-30 — retained for traceability, not current acceptance:

- Original platform baseline: 4 passed.
- PostgreSQL suite: 22 passed, including rollback/isolation/idempotency/lease/restart cases;
  one installed Starlette/httpx deprecation warning.
- Frontend npm ci/build passed, Vite 8.3.1 / Node 24.15.0; high-level audit: zero vulnerabilities then.
- Edge + built GUI + PostgreSQL smoke: workspace creation, busy/error feedback, SSE updates,
  cancel ack, mobile layout and API restart. Provider execution was disabled.
- Five MCP tools exercised with real API; no provider operation.
- Legacy test_sessions.py: 30 assertions passed; test_proxy_pool.py: passed.
- Real GitHub login and external provider/paid-compute gates were not completed.
- Owner cleanup completed: ai-experiment-workspace-postgres-1 and postgres:16 removed;
  old volume retained, other project's PostgreSQL unchanged.

These historical passes do not validate SQLite, replacement auth, scheduler execution or new CLI.

## N1 CORE - durable redacted run-log deltas to a collapsed Notion toggle (local acceptance)

Status: CORE is implemented and locally accepted. The service is UNWIRED: no API, CLI or GUI
exposes it and no lane auto-queues its job, so the macro items M3/M4/M5 and the overall Notion
log-mirror feature checkbox stay unchecked. Nothing in this section claims the feature is
product-reachable, and no live Notion insert, rendering or rate-limit behaviour was exercised.

Checked CORE criteria

- [x] One collapsed toggle per mirrored run page. A bounded child read adopts exactly one usable
      toggle carrying this run's marker; duplicates, a wrong block type, a moved toggle or an
      unverifiable child list park instead of writing.
- [x] Durable redacted batch. The selected records are joined and passed through the project's
      existing fail-closed credential gate before anything is hashed or sent; the redacted batch,
      its marker, its sequence range and its SHA-256 are pinned in `notion_log_syncs`. The pinned
      bytes are authoritative afterwards and are never rebuilt from the retained rows, so new
      output, a retention prune or a changed log generation cannot alter or empty what is sent.
- [x] Batch-boundary safety. A credential whose introducer is inside a batch and whose value would
      continue in the next one parks `NOTION_LOGS_REDACTION_UNSAFE` with zero provider calls, no
      pin and no acknowledged position moved. This is a bounded fail-closed gate, not universal
      secret detection; the documented bounds are continuations shorter than eight token
      characters and credentials that carry no recognized introducer.
- [x] Readback by exact block ID. Every created block is re-read and compared (type, language,
      caption, text, parent, trash state) and the whole pinned payload is re-hashed before any
      acknowledgement.
- [x] Fence on every call and every transition. A live claim, the current binding revision,
      enabled + READY, a non-empty data source and the run's ACK page mapping are re-proved
      immediately before each provider call and inside each durable transition.
- [x] Serialized recovery. An in-flight attempt refuses recovery even when its lease looks
      expired, a phase that may already have been dispatched (`SEND_INTENT`) is never reset by
      absence, and only a settled ambiguity may reset the specific phase. Recovery makes no
      provider call and never rewrites a claim.
- [x] Raw local `run_logs` rows are never rewritten, redacted in place or cleared, and the
      released retention rule is untouched.
- [x] Backwards compatibility. Workspace schema 9 -> 10 is an additive staged-copy step; the
      catalog version stays 4; a v9 source still reads and exports, and a v9 archive still
      restores (the restore stages a copy and migrates that copy).

Local acceptance evidence (final frozen source, pinned CPython 3.12.3 / pytest 8.4.2)

- N1 CORE suite plus backwards-compatibility suite: 83 passed (64 + 19), exit 0, 36.66 s pytest,
  37.95 s wrapper wall.
- Focused redaction/batch-boundary gate: 9 passed, exit 0, 4.33 s. The two pre-existing redaction
  tests (split across stored rows; residual residue) still pass, exit 0.
- Earlier final fence/recovery round: 51 passed plus 1 pre-existing warning, exit 0 (68.76 s), and
  82 passed plus 1 skipped, exit 0 (68.63 s). The skip is the pre-existing Windows
  symlink-privilege case at `test_backup.py:393`; it counts as unpassed.
- Layout and mirror regression after the documentation change: 27 passed plus 1 pre-existing
  warning, exit 0 (34.74 s).
- Every suite uses real temporary SQLite files and a local recorded transport boundary. No fake
  external success and no live vendor call is part of this evidence.

Defects found in review and fixed (each with a durable regression)

- A persisted pending batch was rebuilt from live retained rows, and an existing PREPARED pin could
  be overwritten. The pin is now authoritative and immutable while any pending intent exists.
- `finish` could mark a run SYNCED while a batch was still unresolved, and the acknowledgement
  result was not checked before settling.
- Recovery could reset an UNCERTAIN phase while the owning job was still running, and accepted
  blank or credential-shaped reasons.
- The external-call fence was proved at attempt start instead of before every call, so a binding
  change or lease loss mid-attempt could still reach the provider.
- The call budget is a service-call budget: a child-list call may issue two HTTP requests, and
  every request is separately bounded by the lane's production 50 s job deadline and its own
  request timeout.
- Rich-text length is counted in UTF-16 code units consistently at the application and transport
  boundary (astral characters count as two).
- An incomplete child scan fails closed instead of inferring absence or uniqueness from the
  scanned prefix.
- A credential split across the batch boundary could leave an unlabelled continuation in the next
  batch.

Strict bounds

- 2 read pages per child scan; 16 service calls per attempt (at most 32 HTTP requests, each
  bounded by the production 50 s job deadline with a 10 s finalization margin); 50 records or
  16 000 characters per batch; 2 000 UTF-16 units per block; 8 blocks per batch.
- A partial, oversized or unverifiable scan parks `WAITING_USER` for a manual decision; it never
  writes, and absence inside a bounded read is never treated as proof.

Not proven here

- No real Notion insert was attempted, no real collapsed-toggle rendering was observed, and no
  real 429/529 `Retry-After` behaviour was exercised.
- A toggle that has accumulated more than the bounded two pages of blocks cannot be reconciled
  automatically; that shape requires an owner decision.

Gate state as recorded by the root (not re-derived by N1)

- Tailscale Serve and the two-device proof: not run.
- cpu Save: UNCERTAIN, max 1, used 1, remaining 0.
- Native CLI calls: 11, remaining 0.

Incident record

- The protected previews on ports 8781 and 8799 were stopped by an older CP2 worker's global kill
  command; there is no per-PID causal receipt. The root verified both are absent. N1 performed no
  cleanup and no restoration.

Full platform suite record (pinned interpreter, unbuffered, one child process per run)

- Run 1: 393 passed, 1 failed, 4 skipped, 1 warning in 368.35 s. The failure was
  `agent_platform/tests/test_workbench.py::test_generated_notebook_uses_shared_supervisor_and_effective_saved_cap`:
  the generated notebook's child process had not written `child.pid` before the recorded one-second
  limit had already raised and the bundle was reported TIMED_OUT. That test is not in an N1 path.
  The wrapper did not capture this run's exit code; pytest's own summary line reports the failure.
- Isolation: the same test alone passes (1 passed, exit 0, 3.59 s). That supports a timing
  inference for the first run and does not establish the cause.
- Run 2, identical command on identical source (the repeat is justified by the failure above):
  394 passed, 4 skipped, 1 warning in 334.88 s, exit 0.
- The 4 skips are the unchanged baseline skips and count as unpassed: the accounts Windows symlink,
  the backup Windows symlink privilege (WinError 1314), the optional exact-pinned W&B SDK contract,
  and the POSIX-only workbench process-group containment.
- No N1 source file changed between the two runs; only this documentation was appended.

## CP2 - workspace account access: committed slice, acceptance evidence, honest limits (2026-10-03)

Slice: workspace-scoped account access. Catalog schema 4 holds workspace grant rows; the capability
set is derived from the caller's role in that workspace; the desktop panel reads one scoped payload
and grants/revokes against the same scope key (owner, workspace_id, account_ref).

Commits: core "Add workspace launch authorization core with injected grant policy" (6e9515bc),
snapshot "CP2: workspace account access, scoped capabilities and desktop GUI" (0104c3f4),
tracking-test repair "Fix tracking restart test lifecycle" (a9fa03dc, the frozen tested revision).

Acceptance evidence on a9fa03dc (blob hashes in the root-visible report):
- Desktop GUI QA: 8 scenarios, 315 checks, 0 failed (api 74, owner 34, member 37, viewer 37,
  wsowner 24, ts401 16, switch 35, mutation 58); all 7 browser profiles removed by exact path; the
  earlier incident directory was preserved.
- Focused backend: workspace account access and launch authorization tests green (23 + 20).
- Combined suite, guarded harness, pinned venv Python 3.12.3 / pytest 8.4.2, `agent_platform/tests
  -q -rs`: 437 passed, 4 skipped, 1 warning in 434.59s; pytest return code file exactly 0.
- Baseline skips (counted unpassed): Windows symlink in test_accounts, WinError 1314 symlink in
  test_backup, optional exact-pinned W&B SDK contract, POSIX process-group containment in
  test_workbench.
- Desktop build: vite build exit 0 -> dist/assets/index-Cl39VqU3.js (229.02 kB) and
  dist/assets/index-KdwlgRm_.css (26.81 kB).

Evidence limitation, recorded as a fact: the OS exit code of the pytest child for that final run is
UNAVAILABLE. The detached wrapper's timeout path ended before it appended its `child_os_exit` line,
so no OS-level receipt exists; the child process was observed absent afterwards, no worker killed it,
and the pytest return code file independently reads 0. No claim is made here about proven interpreter
teardown, and the empty faulthandler stack file is NOT treated as proof that nothing crashed, because
the watchdog is cancelled as soon as pytest returns.

Run history, recorded because these runs are explicitly NOT acceptance:
- N1 revision 845a22cf (prior slice): 394 passed, 4 skipped, exit 0.
- CP2 attempt A used an unguarded helper that ran pytest at module top level. Under Windows spawn the
  SDK child re-imports __main__ as __mp_main__, so the child re-ran pytest (nested progress inside
  captured stdout; a 2s bound observed as ~20s) and could overwrite parent receipts. Root diagnosed
  this from the log and the helper; the helper now keeps all operational work in main() behind
  `if __name__ == "__main__"`, and the focused re-check of the two affected node ids through it was
  2 passed with OS exit 0. No product code, test deadline or assertion was changed for this, and
  attempt A is not evidence of product flakiness.
- CP2 attempt B ran the guarded helper and was interrupted at 65% + 11 items with no exit file and no
  summary: unknown outcome, not acceptance, not repeated as a failing-test retry.
- CP2 attempt C is the accepted run recorded above.
- The first CP2 combined run (unguarded, 1 failed / 436 passed / 4 skipped) legitimately failed on the
  tracking restart test, which is why that test was repaired.

Tracking-test repair: test_refresh_restart_quarantines_intent_without_clearing_cache now stops the
coordinator immediately after initialize(), asserts it is not running before any workspace, run or
job is created, and closes each app in a finally block. The coordinator ticks every 0.5s and
dispatches tracking.refresh jobs itself, so the test was racing a second consumer of the queue it
dequeues by hand. This is a deterministic test-lifecycle correction; it is not claimed as the
confirmed cause of any earlier full-suite failure, and production queue, scheduler and reader were
not modified.

Open gates (not claimed complete): no real Tailscale Serve run and no two-device proof; identity is
exercised through the injected tailscale-user-login header in fixture-based tests only. Live Kaggle
cancellation and checkpoint acceptance remain OPEN: both frozen run attempts stay SUBMISSION_UNCERTAIN,
no provider operation, cancellation, status query or reconciliation was performed and none is
permitted, there is no terminal checkpoint proof, and the native run budget stands at max_runs=1,
used=1, remaining=0. No historical state migration is claimed. Desktop QA
is browser automation against a fixture app, not a production deployment. Macro milestones M3, M4 and
M5 remain unchecked. No credentials were read or printed, no vendor API was called, no native agent
CLI ran and no Kaggle session operation was used for this evidence.

## CP2 follow-up - empty-bootstrap / global-refresh connection state (2026-10-03)

Slice: an App-only follow-up on the CP2 workspace-account surface. A successful identity plus
workspace-list read now reports a healthy connection even with zero workspaces; the global Refresh
carries its own single flight and pending state (immediate on click, `aria-busy`, disabled button,
neutral "Checking connection..." instead of a false Offline); and the selected workspace is read after
the awaits, so a selection made while the list was in flight stays selected. Scoped account access,
catalog schema, grant storage, backup/export, the MCP tools and the existing tests are unchanged.

Source commit: "Report a healthy connection for an empty workspace list during global refresh"
(0b5f5e3). Files: `agent_platform/frontend/src/App.tsx` (+27/-8) and the new
`agent_platform/tests/desktop_qa_connection_state.py`. Working-tree App.tsx sha256 FE2BCB8A...; the
committed blob is the repository's ordinary LF-normalized form (009C32C7..., 63021 bytes), and the new
QA file is committed byte-identical to its reviewed form (77766806...).

Evidence, fixture-based on this PC (temporary SQLite catalogs, fake inventory installed before
Platform.initialize, no scheduler tick, no provider, credential or network peer):

- Build (isolated outDir; the served dist is never written by QA):
  `npm.cmd run build -- --outDir %TEMP%\cp2-qa-connection-state\dist --emptyOutDir`
  -> exit 0, 9.8 s, tsc -b + vite 8.3.1, index.html 57E10A99..., assets/index-YjdfqJ_f.js
  D59E6448....
- QA: `python agent_platform/tests/desktop_qa_connection_state.py --shots
  %TEMP%\cp2-qa-connection-state\shots --dist %TEMP%\cp2-qa-connection-state\dist`
  -> nine browser scenarios, 304 named checks, zero failures, 114.0 s; the invoking background job
  reported completion as exit code 0, and the harness records its own PID 13640 and duration in the
  report. No OS-level exit receipt beyond that reported completion is claimed.
- Scenario/check breakdown: bootstrap-empty-owner, bootstrap-empty-member and bootstrap-empty-viewer
  (25 each: a healthy empty list reports Connected with no Offline or API-unavailable text, the owner
  create form stays enabled, member/viewer keep the existing no-create prompt, and no workspace or
  account row is invented); hold-startup (28: an actually issued `/v1/workspaces` response held in
  flight, pending observed while that exact request is still unfinished, no second bootstrap from
  duplicate dispatches, release -> HTTP 200 and a healthy shell); duplicate-click (22); hold-selection
  (24: global Refresh held open on A, B selected while it is still held, B stays selected with B's own
  scoped accounts/capabilities unchanged after release); failure-recovery (60: 503 on `/v1/me`, 401 on
  `/v1/me` and 403 on `/v1/workspaces`, each readable, pending cleared and capabilities failed closed
  with no invented owner fallback, then one explicit Refresh recovers the shell); switch (36 = the
  prior 35 plus one served-build check) and mutation (59 = the prior 58 plus one).
- Falsification: the same empty-list scenario against a copy of the pre-fix bundle fails 4 checks and
  reproduces "Offline - retrying" / "API unavailable" for a healthy empty list, so the new checks are
  not vacuous.

Local receipts (this PC, not repository artifacts): `%TEMP%\cp2-qa-connection-state\` holds
connection-state-report.json, final-run.log, build.log, 16 desktop screenshots under `shots\` and the
pre-fix falsification receipt under `shots-prefix\`. The previously preserved incident directory was
not touched.

Honest limits: the automatic full backend suite was NOT rerun for this App-only change, and the
earlier 437 passed / 4 skipped evidence belongs to its own recorded backend source - it is not
re-claimed here. Direct duplicate invocation of the internal singleflight callback was not DOM-proven
(React suppresses clicks on a disabled button: four dispatched duplicates were each observed with
disabled=true); the disabled-button and no-duplicate-network behavior was proven, and the single
flight remains defense in depth for programmatic callers. QA served the isolated build through a
QA-only ASGI overlay because the app resolves its frontend directory from `__file__` and exposes no
settings seam, so the bundle the local preview served was not replaced while testing.

Open gates (unchanged, not claimed complete): no real Tailscale Serve run and no two-device proof -
identity is exercised through the injected header in fixture-based tests only, and the second-device
gate is deferred by the owner. Live Kaggle cancellation and checkpoint acceptance remain OPEN: both
frozen run attempts stay SUBMISSION_UNCERTAIN, no provider operation, cancellation, status query or
reconciliation was performed and none is permitted, there is no terminal checkpoint proof, and the
native run budget stands at max_runs=1, used=1, remaining=0. No historical state migration is claimed.
Desktop QA is browser automation against a fixture app, not a production deployment. Macro milestones
M3, M4 and M5 remain unchecked. No credentials were read or printed, no vendor API was called, no
native agent CLI ran and no Kaggle session operation was used for this evidence.

N2 bounded Notion log-delta checkpoint, 2026-10-03 (temporary SQLite, real local app, fixture provider transport; based on published `0bca07156edee64f06ad3d8946f83773b65b1c94`):

- **Scope delivered.** A bounded automatic log-delta producer now runs on the single existing fair
  Notion lane (no new lane, service, table, column, index or migration — workspace schema stays at
  version 10, and catalog, backup/export and the frozen N1 core files are untouched). The scoped
  `logs-status` / `logs-sync` / `logs-confirm-absent` surface is exposed through the real API and the
  scoped CLI, status is served from cached state only, and the desktop panel is one collapsed
  `<details>` nested inside the existing run-mirror panel, reading the scoped GET with guarded polling
  (3 s active, 10 s idle, paused while hidden, one GET in flight per scope, every response fenced by a
  WS+RUN scope and a generation) and giving immediate action feedback on the owner write.
- **Preserved N1 behaviour.** Redaction of mirrored deltas, durable pending pins, readback of the
  acknowledged cursor and the explicit uncertainty-recovery path are unchanged; the recovery action
  still requires an explicitly checked box plus a bounded reason and still says that confirming queues
  one new durable attempt on the same pinned batch.
- **Source.** `96dce51` (N2 core), `f06db08` (app lane, scoped API/CLI, desktop panel), `ff3dd78`
  (full-app integration QA), `fa805c1` (QA gap fix), `a41e54c` (doc evidence), `50d9f36` (whitespace
  trim) on top of `0bca0715`; every file the N2 commits own is byte-identical to its pre-rebase
  revision (15/15 by git blob id), `App.tsx`, `test_tracking.py`, `desktop_qa_connection_state.py` and
  the three CP2 docs are byte-identical to the published base, and the protected production diff is
  empty. `git diff --check` passes.
- **Combined backend suite, once on the frozen source:**
  `python -m pytest agent_platform/tests -q -rf -p no:cacheprovider` →
  **516 passed, 4 skipped, 1 warning in 382.13 s**, real OS **exit 0**. The four skips remain unpassed:
  accounts symlink (`OSError`), backup symlink (`WinError 1314`), the optional exact-pinned W&B SDK
  contract (SDK absent) and the POSIX-only workbench process-group containment
  (`skipif os.name == "nt"`). Two neighbouring tests that could look like skips actually passed here
  (Windows-junction rejection and the Job-Object exact-child-tree exit).
- **Legacy self-checks:** `python test_sessions.py` → `OK (0 fail)` and `python test_proxy_pool.py` →
  `PASS: lan thu lai dung ket noi MOI, ca chong chet da bi don`, both real OS exit 0, both mock/internal
  only — the `--live` path is unreachable without an explicit flag and was not used.
- **Combined React build:** `npm run build` in `agent_platform/frontend` → exit 0,
  `dist/assets/index-BIjFOm34.js` sha256 `24703b06b4bc3b8de983ebb399ffb6a3c88aa4388a6ec001fa5e84fbfee0cca3`
  (240.14 kB), `dist/assets/index-PeKKBnG4.css` `9ac0c8546ce9174d5fe9a5c0f13aabf6b833dfba230e86e7fdd772523e0de8f4`
  (unchanged from the pre-rebase build) and `dist/index.html`
  `41e2b58477436c06a913cce83e64f6ed7131bf625ddcb422d22d5d542b215a1d`.
- **Full-app headless smoke, once on that build:**
  `python -m agent_platform.tests.desktop_qa_notion_logs_integration --shots <dir>` →
  **94 checks, 0 failed** (owner 30 / roles 45 / switch 19), OS exit 0, 52.51 s, runner PID 19064, source
  HEAD `ff3dd78`. It serves the built frontend from the real app on loopback over a real temporary
  SQLite catalog plus real per-workspace SQLite files with the vendor adapter offline (0 calls) and the
  coordinator loop never started, and it proves from the live DOM that the log section is nested inside
  the run-mirror panel and nowhere else (`mirror_panels 1, log_panels 1, document_log_panels 1,
  inside_mirror true, open false`), that the owner write reaches the real route with 202 and leaves
  exactly one durable `notion.logs.sync` job for that run, that a member, a viewer and a workspace owner
  without the integration capability each see cached state with no write control and are refused 403 by
  a direct POST **with and without the configured Origin** (job table and both cached rows unchanged),
  and that switching run/workspace moves the panel with the selection. The 32 isolated component/race
  checks from the earlier panel run were **not** repeated because the panel blob is unchanged
  (`1cf2524c2c92e386ca605480eb9888798903b0e9`).
- **Correction recorded.** An earlier composition claim said the member/viewer/capability-less-owner
  refusals were proven "with the configured origin too"; in fact only the `sync` POST carried an
  `Origin` variant, so a `confirm-absent` 403 could have come from the origin guard rather than the
  authorization check. Three checks now send the same bounded `confirm-absent` write with the
  configured Origin per identity (91 → 94 checks). The product code was not changed for this.
- **Receipt limitations, stated plainly.** Real OS exit codes were recovered with kernel handles
  (`OpenProcess`/`GetExitCodeProcess`) opened while the suite was live, because Windows PowerShell 5.1
  `Start-Process -PassThru` returns an empty `.ExitCode`; the legacy self-checks were invoked twice for
  that same reason (attempt 1 stdout, attempt 2 exit code, both agreeing). The final smoke overwrote the
  pre-rebase report JSON and screenshots at the same paths, so the pre-rebase totals (91 checks, 39.8 s,
  exit 0) survive only in `_n2_receipts/integration_all.txt`. The whitespace trim that closed the two
  `git diff --check` findings is proven identical modulo whitespace (non-whitespace byte delta 0), so
  the accepted suite and smoke were deliberately not re-run for formatting.
- **Open gates (unchanged, not claimed).** No live Notion log-delta round trip was performed or is
  claimed: the provider adapter is an offline fixture and no Notion or Kaggle traffic occurred. No
  inbound team comments or Notion Notes handling and no general training-proposal completion is claimed.
  No real Tailscale Serve run and no two-device proof — identity is exercised through the injected
  header in fixture-based tests only, and the second-device gate remains deferred by the owner. Macro
  milestones M3, M4 and M5 remain unchecked, the frozen live-Kaggle cancellation/checkpoint statements
  above stand unchanged, and the native run budget remains max_runs=1, used=1, remaining=0. The local
  preview at 8781 and the frozen services were not touched, no credentials were read or printed, and no
  vendor API was called for this checkpoint.

## Training proposal execution - owner-approved synthetic local CPU acceptance (2026-10-04)

- **Delivered path (owner-approved).** A persisted research proposal whose task kind is TRAINING can be
  approved by its owner and run locally: `AskCreate` -> planner/coder/analyst research -> `req_<32hex>`
  proposal -> `POST /v1/workspaces/{ws}/requests/{rid}/run` with `{"confirm": true}` and an
  `Idempotency-Key` -> task-aware execution spec -> `RunService.launch` -> `run.submit` ->
  `RunExecutionService.execute_submission` -> `LocalBundleStore` -> `LocalNotebookEnv` on the real
  supervisor. The recipe stays the existing `training.linear_synthetic` on the built-in
  `training_linear.py` with the pinned synthetic inputs: no new recipe registry, framework, provider,
  GPU path or dependency download, and the Processing entry point and its reviewed runner reference are
  byte-for-byte unchanged.
- **Required contract.** The Training proposal result schema pins the protected four-cell template, the
  runner reference, a preflight that writes and re-reads a bounded checkpoint, the registered finite
  metric (`mse`, minimize) with an optional metric list, a bounded integer seed, dataset/split identity
  and provenance. Schema, version, metric, dataset, split, scope, direction and
  `synthetic_data_policy` are accepted only as non-whitespace strings, and a data declaration that
  names another `notebook_type` is refused at admission. All of this is refused before any run or job
  row exists, and approved values and the pinned evaluation hash are preserved unchanged.
- **Checkpoint acceptance (structural).** The opt-in `checkpoint_validation: structured-record-v1` is
  pinned in the Training proposal schema and any other value is refused at bundle creation. At both
  execution and collection time **every** declared checkpoint-labelled artifact must be a bounded JSON
  record with a structured `state`, a canonical SHA256 over that state, exact
  code/data/evaluation/compatibility pins, a Python runtime matching the pinned runtime under the
  existing rules, and a bounded integer progress step. A checkpoint history is supported and at least
  one record is required, so an earlier malformed or forged record can never hide behind a later valid
  one. This is structural acceptance only: no mathematical correctness of the generated model state is
  claimed, `official_score` stays false and comparability stays unverified.
- **Regression falsifications actually observed.** Against the reviewed pre-fix source, an admitted
  Training proposal whose main returned a finite `mse` and declared a checkpoint with a missing `state`,
  a rehashed forged `code_sha256` pin or a `3.0.0` runtime was accepted with `RunStatus.SUCCEEDED`, and
  loose contract-field values were accepted; against the multi-checkpoint pre-fix source a
  malformed-first / valid-last pair was likewise accepted with `SUCCEEDED`. All of these now fail with
  no `output/result.json` and no success evidence, while the valid singular checkpoint and the
  two-valid-record case still succeed with hash-verified artifacts.
- **Evidence (actual).** Full platform suite on the frozen rebased source (`agent_platform/tests`,
  Python 3.12.3 / pytest 8.4.2): **555 passed, 4 skipped, 1 warning, 414.97 s, actual OS exit code 0**,
  child pid 16344 and a 900 s deadline not hit. The four skips are environment-gated and remain
  unpassed (POSIX-only process-group containment, the optional exact-pinned W&B SDK contract, and two
  Windows symlink-privilege checks). Focused runs were 39 / 31 / 16 passed, exit 0 throughout. Durable
  receipts are under `%TEMP%\training-proposal-checkpoint-review\`, and the detailed slice record is
  `agent_platform/docs/TRAINING_PROPOSAL_EXECUTION.md`.
- **Sources.** `054cc0c` (owner-approved Training execution path) -> `0354fbd` (contract validation and
  the required success checkpoint) -> `e3f541a` (validate every declared checkpoint record), rebased
  cleanly onto the verified base `89d41ed1a2ab74b496cade461ceebb5de3b55ccd`; the reviewed production
  blobs are preserved byte-for-byte outside the approved Training delta, and `git diff --check` against
  that base passes.
- **Open gates (unchanged, not claimed).** Proposal-sourced checkpoint resume stays explicitly
  deferred: it is refused at the resume API after the persisted source is authorized and before any
  checkpoint read or new intent/job, because the bundle store reloads mutable proposal bytes and a
  rebuilt spec cannot equal a resume spec; direct declared-workload training resume is intact. Real
  competition-data training, dependency or wheel installation, remote and generated-source execution,
  and real native agent/CLI Training proof are neither performed nor claimed. No competition score and
  no mathematical model correctness is claimed, macro milestones M3, M4 and M5 remain unchecked, the
  native run budget stays max_runs=1 / used=1 / remaining=0, no Kaggle traffic occurred, and the 8781
  preview and the frozen services were not touched.

## N2 live Notion log-delta functional checkpoint, 2026-10-04 (frozen source `89d41ed1a2ab74b496cade461ceebb5de3b55ccd`, tree `b97b7e4641c673c5bfdd46cf5a9b37aa7becaea0`)

- **Verdict: LIMITED functional acceptance — PARTIAL, not a full live-procedure PASS.** One bounded
  live round trip through the real production services was performed; the detailed record is
  `agent_platform/docs/NOTION_LOG_LIVE_EVIDENCE.md`. The procedural controls the diagnostic ran
  under failed and are listed as unresolved below, so the overall live-procedure gate stays
  **unchecked** and nothing here is promoted to a completed milestone.
- **Checked functional proof.** Genuine local CPU run `run_fa8256cc5b66410eaac735f570293f81`
  reached a terminal `SUCCEEDED` receipt (the root independently verified the eight artifact hashes
  and the durable run row); five jobs settled `done` at `attempts = 1`; the owned collection
  `699b3df0-2fc9-43f2-b665-a8d79f2950e3` with data source `2b3cff84-26a5-4ef4-9027-7ec7b49db472`
  was created under a positively read parent page; run page `3ee281b5-5ea0-8116-8989-d59156c11cc7`
  (positively not the prior page `3ee281b5-5ea0-81cd-9216-e80ae5601e5f`); one collapsed toggle
  `3ee281b5-5ea0-81cb-9e0e-e0655724dd47`; batch 1 = the run's own logs 1–3 (SHA-256
  `84ee64189a4fba2bf440889668fa46703b415493a7b011140e3d4b547cdb685c`) acknowledged through 3;
  batch 2 = exactly one explicitly disclosed post-terminal diagnostic audit row 4 (SHA-256
  `d99640f7abb1f358ebe8c5c3e988ebc2cac2404edfc90d1b03909d4f57df303d`, equal to the production
  pin) acknowledged through 4; batch 1 blocks, texts and hash unchanged afterwards; and a producer
  plus scheduler-tick no-new-data probe that issued 0 HTTP attempts and 0 appends.
- **Unchecked procedural acceptance (the reason this is PARTIAL).** The vendor-attempt cap was not
  cumulative: the continuation helper hard-coded prior spend, so each new process recomputed a
  fresh per-process budget instead of a running total. Earlier attempt ledgers are not durable
  because every invocation reused the same receipt filenames and two left no artefact at all. The
  in-transport ownership guard was post hoc — it allowed a method and path shape and compared a
  small denylist, never the owned set, before dispatch — so confinement was asserted afterwards
  from recorded targets rather than refused. The helper source hash for the live run is unknown
  because none was captured while it was running. And three successive helper-side defects were
  each fixed and retried instead of stopping for review after the second unsuccessful fix.
- **Withdrawn.** The earlier `27/30` vendor-attempt figure, and every assertion that all attempts
  shared one status class or that the per-category counts were exact, are **withdrawn** as not
  durably supported. This diagnostic's allowance is reported **closed, conservatively with 0
  available** — a conservative closure, not an observation of 30 dispatches having occurred; the
  true count is unknown and any alleged remainder must not be spent. No further vendor or token
  activity is permitted for this diagnostic.
- **Unchanged by this checkpoint.** The N2 source blobs `96dce51`, `f06db08`, `ff3dd78`,
  `fa805c1`, `a41e54c` and `50d9f36` on base `0bca07156edee64f06ad3d8946f83773b65b1c94`, the 15/15
  byte-identical blob check, the panel blob `1cf2524c2c92e386ca605480eb9888798903b0e9` and the N2
  dist hashes all stand exactly as recorded above; the frozen source worktree was not modified
  (empty tracked diff, no commit, no push, no pull or rebase). Checkbox states are untouched: macro
  milestones M3, M4 and M5 stay unchecked, the M5 Notion delta-log item stays unchecked, and every
  N1 CORE checkbox keeps its recorded value. The frozen live-Kaggle cancellation and checkpoint
  statements stand unchanged; the native run budget remains max_runs=1, used=1, remaining=0; and
  the product's native cumulative count remains 11 launches with 0 remaining allowance.
- **Not claimed.** No runtime performance, latency or ETA figure; no continuing training stdout;
  no GUI, Tailscale, CLI, export or inbound-comment behaviour; no Kaggle traffic; and no model
  score or mathematical correctness. The local preview at 8781 and the frozen services were not
  touched, and no credential was read or printed by this documentation change.

## Proposal-sourced Training resume - checkpoint continuation from a frozen parent (2026-10-04)

- **Reviewed source.** This checkpoint publishes the locally reviewed slice whose final local commit was
  `6c8defd436b22689c3f2465bcc1858d91f568bd3` (tree `82f9d1045bac6f14b05e157bd136a7c4143c30c2`) on top of
  `fcabac476a255d7e09b1c68c2709caf2cb676ed1`. All ten reviewed Git blobs reproduced identically when
  replayed onto this document's then-current `main` `3ee5d391b3ba72fe27baa6bedc265d73d3dd04a6` (tree
  `1a36018ba4fa94226b158f2b5ed513ec6878db62`), and no production or test file changed beyond that
  accepted slice.
- **Delivered path.** `POST /v1/workspaces/{ws}/runs/{id}/resume` with `{"additional_steps": N}` and an
  `Idempotency-Key` now continues a **proposal-sourced** TRAINING attempt that stopped `FAILED` or
  `CANCELLED` on the local provider instead of refusing it. Admission requires the source owner, the
  existing workspace write role and the existing launch authorization, a persisted terminal execution
  receipt in the same state, and at least one durable promoted checkpoint row carrying the
  `verified-after-process-tree-termination` promotion receipt. Only declared promoted rows are
  candidates: a file that merely exists under `output/` is never a resume point.
- **Continuation, budget and provenance.** The child spec is the persisted parent intent copied verbatim
  plus exactly the resume envelope (`resume_state`, `parent_run_id`, `resume_bundle_ref`,
  `resume_manifest_sha256`, the inherited `logical_run_id`, and `config.steps` = selected step plus
  `additional_steps`); every other field and config key must be identical, and queue dispatch re-derives
  the expected child from the durable parent and re-checks the requester before any bundle or
  environment work. The total target step count must be an integer strictly greater than the selected
  step and at most **200**, so a resumed attempt cannot extend the accepted bounded local CPU contract;
  direct declared-workload resume keeps its own unchanged bounds. The child bundle is rebuilt from the
  frozen parent manifest (source, helper modules, inputs, harness, wheels and proposal pins), so editing
  or deleting the live proposal source, the saved diff or the workspace data/evaluation contract cannot
  change the resumed experiment, and a changed current runner source cannot replace the parent's frozen
  harness.
- **Durable history and bounded reads.** Every declared promoted row is re-read from the immutable parent
  bundle, checked against its stored size and hash, structurally validated (canonical state hash, pins,
  runtime, bounded step) and then selected deterministically: the highest valid integer step wins, an
  identical canonical state may win a tie, conflicting states at the highest step refuse, and an earlier
  invalid record refuses the whole history. History is read in pages of 100 artifact rows and the review
  is refused once paging reaches 500 rows, so an exactly 500-row history is refused and 499 is the
  largest accepted history; that bound counts every declared artifact row of the attempt, not only the
  checkpoint-labelled ones. The declared size must be an integer inside the single 20 MB
  structured-record limit and must equal the real file size **before** any bytes are read, with the
  read bytes re-checked against the stored size and hash afterwards.
- **Idempotency.** The same key and body return the same child without a second launch, a changed body
  under the same key is a `409` collision, and this holds across a real platform restart on the same
  temporary SQLite catalog and artifact paths, with the child still completing from the frozen parent
  on the new runtime.
- **Honest scope of the evidence.** Validation is local and real: real temporary SQLite catalogs, the
  real `LocalNotebookEnv`/supervisor CPU path, genuine stopped `FAILED` and `CANCELLED` parents with
  verified promotion, and Python 3.12.3 / pytest 8.4.2 through the existing guarded runner. The standard
  suite ran once on the final frozen source: **576 passed, 4 skipped, 1 warning in 502.40 s, actual OS
  exit 0**, the four skips being environment-gated and still **unpassed** (POSIX attempt process-group
  containment, the optional exact-pinned W&B SDK contract, and two Windows symlink-privilege tests). The
  shipped producer promotes only `output/checkpoint.json`, so exactly one promoted row is real and every
  extra history record in the tests is an explicitly labelled fixture row; the continuation controls
  prove the harness handed the admitted fixture a usable continuation and that it executed only its
  additional steps, with no claim about arbitrary generated model correctness. No remote,
  Kaggle-generated-source, competition-data, dependency-download or real agent/CLI training is claimed
  for this path.
- **Still open (unchanged).** Real competition data and dependency/wheel installation for proposals;
  Kaggle unknown-submission, cancellation and live-latency behaviour; cross-provider transport; an
  actual second-device Tailscale session; the true automatic Analyst loop and the native BYO-agent path.
  Macro milestones M3, M4 and M5 stay unchecked, the N1 and N2 Notion checkpoints stay exactly as
  recorded (the N2 live log-delta diagnostic remains **PARTIAL**, with no retroactive full pass), the
  native run budget stays max_runs=1 / used=1 / remaining=0, paid compute stays off, and the live
  preview, its database and its ports were not touched by this checkpoint.

## Notion human Notes import - read-only backend, API and CLI checkpoint (2026-10-04)

- **Reviewed source.** This checkpoint publishes the independently reviewed imported-Notes slice at
  commit `4cbf0a2767e11f96fa2889ebe71e5fc27a63f982` (tree `75ae2d906bc33f7f7a843f345633f5bfbaf1d09b`,
  parent `0d1bad6d55a5e3ae106a0ceb186bc7e28ded8138`) on base `6fca18f59d2ea7fb4486e98bf469ab6b4c8de5e2`
  (= `origin/main` at publication time). Thirteen files change against that base and no production or
  test file outside those thirteen is touched by this documentation-only append. The accepted blob
  hashes of the changed production and test files are recorded in the private verification receipts
  kept outside this repository checkout; the reviewed blobs are preserved byte-identically here.
- **Delivered path.** One mapped run page's team-owned rich-text `Notes` property is imported as
  **data** only. An owner-triggered manual refresh queues exactly one durable `notion.notes.sync` job
  which is bounded to 50 s of provider work with 3 attempts and bounded backoff; the cached projection
  (`GET /v1/workspaces/{ws}/runs/{id}/notion/notes`), the bounded append-only revision history
  (`.../notes/history`, `after_revision` 0..1e9, `limit` 1..100, default 20) and the CLI parity
  (`notion notes-status|notes-history|notes-refresh`) serve every read with no provider call, no job
  and no write. The platform's own `runs.notes` and the append-only `comments` are never overwritten,
  imported text is never executed or treated as an instruction, metric, status or tool output,
  `page_editor_id` stays the page editor and never the notes author (`notes_author` is always
  `unknown`, no provider user is mapped to a team identity), and the provider port declares only
  `assert_job_active` and `get_run_notes`, so no code path in this slice can write to Notion.
- **Six corrected findings.** An independent review produced six material findings, each fixed minimally
  inside the same thirteen-file write set and each with its own regression test: (1) a repeated
  identical partial read appended a duplicate diagnostic, now deduplicated against the latest
  **observed** revision while a genuine revert still appends; (2) a missing, empty or wrong-typed
  captured actor bypassed the production owner probe, now refused with an explicit category and zero
  HTTP before any transport call; (3) `begin` accepted any live claim and could overwrite the row's
  `job_id`, now fenced on the claim's durable kind, its own stored payload binding/run and row
  ownership; (4) only a page-level `request_status` plus the mention limit were honoured, now
  including a page-level or property-level `incomplete` status, a `has_more` value and unaccounted
  rich-text item types; (5) every cached status read loaded and hashed all comment bodies, now a cheap
  indexed watermark (count, insertion order, latest timestamp) with a SQLite-authorizer test proving
  `comments.payload` is never read; (6) page handles were unvalidated, now validated as provider UUIDs
  before any provider path and when the cached handle is projected. The twenty new tests were falsified
  against the previously committed code first (**18 failures, 2 passes** there, the 2 guarding
  behaviour that already existed) and all 20 pass at the accepted commit.
- **Last-good preservation.** A complete empty value clears the current text with a recorded `empty`
  revision, while a missing property, a wrong property type, an explicit partial declaration, the
  documented 25-mention limit, an oversized value and any unrecognized shape are labelled refusals or
  diagnostic revisions that never replace or delete the last complete value, so a provider-side
  truncation can never read as a human deletion. A two-sided edit is reported once with both durable
  baselines and is never re-derived after the baseline moves.
- **SQLite v11 compatibility.** The workspace step stays `WORKSPACE_VERSION = 11` and additive:
  `SUPPORTED_WORKSPACE_VERSIONS = (9, 10, 11)`, a version 9 or 10 workspace still opens and migrates
  forward, a v11 archive restores with its imported notes history intact, and a future version is
  refused. The catalog version is unchanged at 4.
- **Verified evidence, real OS exit codes on frozen source.** Focused Notes suite
  `python -m pytest agent_platform/tests/test_notion_notes.py -q -rf`: **63 passed** (37.9 s wall). Ten
  related suites (mirror, logs, log queue, log wiring, workspace backup compatibility, backup, sqlite,
  API, Tailscale access, launch access): **270 passed, 1 skipped**, 206.9 s, actual OS exit **0**. The
  standard full suite `python -m pytest agent_platform/tests -q -rf`: **640 passed, 4 skipped**, pytest
  608.38 s, wall 611.6 s, actual OS exit **0**, PID 10536, the 900 s deadline honoured, and the changed
  file SHA-256 pins identical before and after the run. The four skips are the pre-existing environment
  limits and remain **unpassed**: POSIX attempt process-group containment, the optional exact-pinned W&B
  SDK contract, and two Windows symlink-privilege tests. No live Notion read or write was performed and
  the provider allowance used by this slice is 0.
- **Still open (unchanged, and not claimed).** The **GUI** handoff, a **live** Notion edit followed by a
  real provider read, two-way **export**, **comment import**, provider-user-to-team **author mapping** and
  **automatic polling** are all OPEN; macro milestone **M5 stays unchecked**, as do M3, M4 and every
  other unpassed checklist item. No runtime performance, latency or ETA figure is claimed, and the live
  preview, the user's database and its ports were not touched by this checkpoint.

## 2026-10-04 — GUI approval checkpoint integrated into latest main

Accepted original slice `ccae7398` (tree `e91c8fa`) and its integrated form `eb49345` (tree
`0f77cee`), cherry-picked unchanged onto `98d468d`: the four slice paths stay byte-equal to the
accepted commit and every other path, including the 230-path backend identity, matches main. One
frozen frontend build returned OS exit 0 in 4.5 s and reproduced the accepted dist byte for byte.
One complete browser acceptance over the integrated real ASGI/SQLite source reported 288/288 named
checks with a real OS exit code 0 in 232.8 s against a 600 s deadline, no unexpected console failure,
and the same fixture profile and durable run/job/event counts as the accepted run.

The runs it executed are the local CPU lane over a private temporary SQLite fixture — genuine
training and processing work, nothing fabricated — while the live agent profile, Kaggle and quota
providers, Notion/W&B credentials and Tailscale stay unexercised and their gates stay open.
Operator-facing behaviour and its limits are documented in
`agent_platform/docs/PROPOSAL_APPROVAL_UI.md`. This checkpoint adds documentation only: M3, M4, M5
and every other unpassed checklist item keep their existing state, no runtime, latency or ETA figure
is claimed, and the live preview, the user's database and its ports were not touched.
### Measured request facts for one research request — integration checkpoint

- **Integrated and focused check passed.** The read-only measured request report (`GET /v1/workspaces/{ws}/requests/{request}/executions`) is integrated on current `main` as the three reviewed local commits; the six committed source blobs are byte-identical to the reviewed revision `385ec5b6ed29d5efa6258813b4e9cb9c1ab401fe`, and all 131 core modules and pytest test files in the integrated tree match that revision, while `main`'s frontend and docs stay unchanged and its manual desktop QA script `agent_platform/tests/desktop_qa_proposal_run_ui.py` is the explicit separate preserved exception. Focused measured-report file plus the architecture boundary check: **30 passed**, real OS exit 0, on the shared Python 3.12.3 / pytest 8.4.2 venv. The accepted full local suite on that same revision is **669 passed, 4 skipped** and was not rerun on the integrated tree because the core blobs are identical; those four environment skips stay UNPASSED. Operator documentation: `agent_platform/docs/MEASURED_REQUEST_REPORTS.md`.
- **Still OPEN.** This checkpoint does not claim live providers, remote compute or team access: the reported Training measurements are local synthetic owner-approved CPU runs, with no real agent runtime, remote/Kaggle/GPU/TPU execution, paid provider, official score, Tailscale team access or Notion/W&B credential exercised. M3, M4, M5 and every other unchecked checklist item keep their existing state.
### Scoped CLI read access to the measured request facts

- **Added.** `python -m agent_platform.apps.cli --api <url> --workspace <ws> --json request executions
  <request_id> [--reference-run-id R] [--after CURSOR] [--limit N]`: one existing `ApiClient.call` GET
  with percent-encoded path ids and cursor, `--json` still the global flag, `limit` default 25 validated
  1..100, reference 1..120, cursor 1..200 before sending, route JSON printed unchanged. Files:
  `agent_platform/apps/cli/__main__.py`, new `agent_platform/tests/test_cli_request_executions.py`,
  `docs/MEASURED_REQUEST_REPORTS.md`.
- **Evidence.** Focused file: 6 passed. Its end-to-end case runs the product CLI as owned children
  against an owned uvicorn over a real temporary SQLite catalog built by the existing deterministic
  proposal harness plus one genuine local CPU run, matching CLI stdout to the route JSON with no row
  changed.
- **Unchanged.** M3, M4, M5 and unpassed items keep their state; live gates open.
- **Final test witness (`c7f580e`).** Focused CLI file: 6 passed, OS exit 0, 11.33 s pytest, 12.796 s of
  a 600 s deadline. Full-row dumps of the actual owned-server SQLite files (request/stage, run, job, event
  payloads) were byte-identical before and after four CLI child invocations. The earlier 22 CLI checks and
  the architecture check stay accepted; four environment/live gates stay open.

### Cached imported team notes in the run inspector — integration checkpoint

- **Integrated.** Notes GUI cherry-picked onto `a17479a` (tree `83c7d1f`) as `81669a0` then
  `6bd0d2d`; the five reviewed frontend/QA blobs equal `93acf00`, no backend file differs from
  `a17479a` (its only backend movement over the tested `52b6170` baseline is the read-only
  measured-report endpoint plus the CLI), and the validated bundle was reused, not rebuilt.
- **Accepted.** Notes matrix **312 checks, OS exit 0, 296.56 s** of 600 s; proposal regression
  **288 passed, OS exit 0, 238.24 s**; build 16.14 s of 420 s.
- **Combined.** `test_notion_notes.py` plus six CLI executions: **69 passed, OS exit 0, 51.68 s**;
  one focused `--only complete`: **58 passed, OS exit 0, 27.61 s**/180 s.
- **Scoped.** Panels keyed `workspace:run:actor`, so a parent refresh cannot collide two panels on
  one key and orphan pollers; cached reads stop at the panel's own 60 s budget, saying so locally;
  the new actor's fresh read, demand-only history and stale held response are asserted.
- **Still OPEN.** Nothing live: no Notion credential/page/acceptance, provider, agent runtime or
  remote compute. Local offline evidence only; M3/M4/M5 and unpassed items keep state, as does the
  UNVERIFIED manual-stop anomaly.

- **BYO local agent CLI composer (checkpoint A, integrated).** Cherry-picked onto `389a352` as
  `6cce2f4` + `d9f32b1`: `AGENT_CLI_*` opt-ins (disabled by default, 5 min/0 repair, caps 1-120 and
  0-3), Windows-native argv launch with no shell, a child environment of fixed OS names plus
  coordinator-named passthrough, profile selection with the credential-owner guard on both request
  routes, and caps kept when no runtime resolves. One coordinator process composes one authorized
  runtime; `codex-local` stays reserved.
- **Evidence.** Local fixture only: the new suite's 10 cases plus the accepted 9 Codex-profile, 13
  shared-auth, 1 architecture and prior proposal selections; the four production blobs are
  byte-identical to the accepted `54c5885`.
- **Still OPEN.** No live vendor CLI was executed, and no API/ACP composition, member-local connector
  or GUI profile selection exists (the GUI still hardcodes `codex-local`); M3/M4/M5 states and the
  four unpassed gates are unchanged.

## Project workload local CPU slice (accepted evidence)

- Accepted scoped checks: 42 passed (guard `project-workload-scope-v3`, PID 13772, OS exit
  0, 69.50 s pytest / 72.53 s wall, six pinned paths unchanged). A direct local run is an
  ETC/Processing task with empty measurements: no metric, no score, no research request.
- Combined integration on this main: 33 passed, OS exit 0, 39.18 s pytest / 45.05 s wall
  (guard `project-workload-integration`, PID 14440, 13 pinned A+B paths unchanged, running
  `test_project_template_workload.py`, `test_cli_project_workloads.py`,
  `test_agent_cli_profile.py`, `test_cli_request_executions.py`, `test_architecture.py`).
- Owner-declared provenance: `run_config.synthetic_data` is a required boolean, e.g.
  `{"column": "value", "transform": "normalize", "synthetic_data": true}` for the shipped
  sample fixture; a pinned file never implies real-world origin.
- Scope: CPU-only direct project workloads. `agent_platform/workloads/project_template.py`
  is the editable example; the four notebook cells, `run_bundle.py`, the runner, the
  supervisor and the manifest stay protected and hash-verified. Reading is bounded, and
  every transform and aggregate is validated finite before any artifact is written.
- Contract and CLI flow: `agent_platform/docs/WORKLOAD_CONTRACT.md`.
- Still OPEN, unchanged here: Research custom-module proposals, Training metric runs, GPU
  execution and live Kaggle dispatch. M3, M4 and M5 are not complete.
## Coordinator runtime descriptor for the request GUI (A2)

- **Accepted source.** `codex/gui-agent-profile-integration` replays reviewed `9840f36`, `7db34f5`
  and `01cee67` onto this main's `3746214`; content-identical to accepted `3cb723b`, so all eight A
  blobs and the eight `dist` files are byte-identical (reused, not rebuilt). Evidence is the raw and
  LF pins in `.receipts/final6-guard.json`; the accepted QA report's head field names its dirty parent.

- **Additive contract.** `GET /v1/me` also projects one cached coordinator runtime descriptor: the
  decision is taken at most once per process and reused by `/me` and every workspace (no probing or
  spawning). `configured` requires a resolved executable, well-formed caps (whole positive minutes,
  nonnegative whole repairs) and a real Boolean authority flag; a neutral save stays open to every
  writer on the descriptor's cap or the server fallback; the shared `cli` profile is owner-only.

- **Fences and keys.** Selection, workspace and descriptor-availability changes advance one dispatch
  epoch, so a response landing after that authority was withdrawn cannot clear the draft or announce
  the withdrawn profile, and a later successful read cannot revive it. Request idempotency keys live
  for the page lifetime, never evicted; excess unsaved intents for a workspace refuse a new intent
  instead of dropping a key.

- **Local evidence, both runs named.** PIDs: pre-append `.receipts/integration-check-1.json` 13948/20156/20360/4712,
  final reviewed `.receipts/integration-guard-final.json` 10856/22284/14632/19276. Both: 30 passed
  (13 descriptor, 10 BYO profile, 6 CLI-execution, 1 architecture), 9 passed with 12 deselected
  (Codex/profile/runtime), 4 passed (Processing/Training admission), served `owner_choice` smoke, 47 checks, 0 failed. Only affected suites ran; the 236-check matrix and backend
  receipts keep their own versions; superseded logs retained.

- **Not claimed.** Only the coordinator-owned local Python stdio fixture ran under a scrubbed
  environment: no vendor CLI, model, provider, credential or remote service. Second peer review
  DEFERRED (no second human peer; none simulated); the full runtime matrix, member-local connector,
  API/ACP composition, live Notion evidence and remote quota failover are not claimed. This section is
  the only doc-only change after the last executed guard; the two BYO documentation sentences changed
  after the guarded build are documentation review only.
## Owner-declared module contracts (CP-B, local integration)

Scope: an owner may declare one module contract in `baseline.module_contract`; the existing request
-> planner/coder/analyst -> owner approval -> local CPU bundle path is reused unchanged. Custom
Processing stays `outputs_only` (no metric, no comparison verdict). Custom Training keeps the
registered finite metric read only from the real run envelope, and two runs with the same pinned
data/evaluation but different owner code stay comparable through the existing `compare_runs`
verdict. Wheel, template, helper and dataset pins stay separate from the owner contract digest: a
declared helper is rendered once at `<bundle>/source/...`, a declared project-local wheel is
installed offline by the existing `pip --no-index` path, and the measured proof is the collected
artifact inventory plus the recomputed contract digest.

Template and scope drift are refusals, never re-pins: an edited template is refused before durable
intent and again after it (the submission refuses before any bundle or CPU child exists), and the
data/evaluation scope is compared over the union of the declared snapshots, so a removed key, an
added key, a `null` and a changed type are all drift. Malformed contracts (non-string payload
types, non-ASCII recipes, and a missing or nulled contract while a pin survives) park the request
or leave the attempt unmeasured instead of falling through to the builtin branch.

Evidence reused: the 59-test focused guard run on the accepted CP-B commit. Integration results,
PIDs and logs are added only if this step actually re-runs the affected nodes.
Integration result: 11 focused node groups (runtime descriptor, architecture, builtin proposal
pipeline, eight named custom nodes) on the A+B tree - 31 passed, 1 warning in 105.38 s, guard PID
20336 OS exit 0, receipts `.receipts/integration-int1.*`. The 59-test CP-B scope and A's 10-test BYO
scope are reused, not rerun; this note and the doc typo fix are doc-only edits after the guard.
### Request-type honesty labels (2026-10-04, source `647c6bbb70ba34b27b4d8148b424f51d1aa2cfe2`, base `3da7ebe1dfcf6769f93edeede498a918fb548a41`)
- Request type list keeps all five saved kinds and marks `EDA`/`Testing`/`Other` as **proposal only**, pointing at New experiment with Notebook type ETC and the matching subtype; the frontend build `npm run build` exited 0 in 9.3 s (PID 4324) and one served smoke case passed 23 checks / 0 failed against the built bundle with a temporary SQLite catalog and an owned browser profile.
- Scoped local acceptance only: the old A/B backend suites were reused from their own sources and no backend test was rerun, so nothing here is native or live evidence; the new `dist/assets/index-DqpxaRs3.js` `d049310e8e7d20a5ec14be2cb30a9c7ab2d989baabc9be093adfcc93465f38bb` was built once and the CSS stays byte-unchanged `7a5be2ff1b2ebcfcfecabd632b5165955f3dd468bd1fffc1ff9be36833ddef64`.
### Notion comments import published (2026-10-04, source `b7125d3b5730ffbaae8cb4052b49ad85bd0017df`, base `8eac7bc8a0f4a4ae3a0a35d114063fea56e14769`)
- [x] One bounded `GET /v1/comments` page is imported into the same immutable notes snapshot with its own attribution, coverage header and marker; a provider-partial read (`has_more`, omitted entries) or an unreadable discussion stays a labelled partial diagnostic, and a cut of the platform's own bounds sets `truncated=True` as well as `complete=False`.
- [x] Publication identity: the five reviewed files are byte-identical to `cd98230` (over `b2444fb`, `29416e5`, `ffe6189`).
- [x] Scoped local fixture evidence only: 8 nodes passed at `cd98230` (PID 21756) and 8 at the integration tree `b7125d3` (PID 19212); 25 passed with the official `agent_platform/tests/test_architecture.py` at `ffe6189` (PID 17356). The 84 (`29416e5`), 73 and 169 (`b2444fb`) runs are reused pre-versions only.
- [x] Recorded: the human-selected MEMBER-LOCAL CLI is required, with B's implementation in progress — not deferred.
- [ ] Live read-comment capability, live comments, a native run, a second device and the live cancellation remain open; the existing Notes panel is reused unchanged and M3/M4/M5 stay open.

### Kaggle observed-identity checkpoint (2026-10-04, source `1880711c460a91e33ed2038ec7841e98c097b953`, tree `d36b6401bd562f2d13b4c07325f88c084d6272ce`, base `cdae3b72a4e87733238379740825fe798e2cce22`)
- Observed remote identity is transactional and fails closed; 25 integration + 1 architecture case at the reviewed source `3233d7a`. Live new-run identity proof and historical `13ef` backfill remain open.
- Slim MCP inventory marked against the real stdio 7-tool proof at `8eac`; this checkpoint changes no MCP code.
- Real Notion comments read capability recorded at `cdae3b7`: two real GETs, owned empty page, ledger 24→26/30; populated human-comment import, any capability gate and UI collapse proof stay open.
- M3/M4/M5 overall, native budget 0, physical second device, real ablation and live cancel remain open. B member-local APIs in progress (runtime `bf966d6`, local only).

---

### Final integration receipt (appended, 2026-10-04)

This section is appended. Every byte above it is the original plan, unchanged.

* Source pin: `93899879a42c5d7711c47efbd1d41e7700c1806a`, tree `93e83e9a34fe84124c4632e4b4e1a9ee29d44d0d`.
* Proven leaf actually executed: six focused nodes, 11.69 s, pid 18524, exit 0, empty stderr - the cross-author Processing approval through a real temporary database and two Tailscale actors, the queued-attempt custom-policy pin refusal, the bounds on every custom-status path, replay after a policy edit, the GPU ask with a fail-closed CPU refusal, and the architecture node.
* Frontend: C's own typechecked build (exit 0); served assets are `assets/index-Dk2w0Qg_.js` sha256 `2936883d913210739df0dcb0c332c1e327f3864081700d9fcc58ef135d9c96fd` and `assets/index-DJO5s9i8.css` sha256 `2e3ce4efb9c009930c6b29cfed914f27bfb26ec79c676cb0629d8c3c26a6f516`.
* Fixtures, plainly not live: those nodes run on fixtures and temporary stores. No native current-AI budget was spent, no vendor or model call was made, no live GPU attempt was run, and no Save, reservation or live-cancel mutation was performed.
* Open, not completed: M3, M4 and M5 macro goals; the native current-AI budget; live GPU; mounted competition or dataset input; custom resume and checkpoints; a terminal cancel proof (the acknowledgement stays active); the physical second device.
* Documentation history: commit `4b82f60` replaced this file instead of appending to it; the commit carrying this section corrects that, and no original line is removed by it.
