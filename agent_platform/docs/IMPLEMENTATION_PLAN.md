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

- [ ] Three GUI sections with workspace/data/evaluation/run detail tabs.
- [ ] Shared API client for CLI/MCP; argparse, exit codes, --json and local workspace/URL config.
- [ ] Project venv/activation only, no global install/PATH/profile/service/autostart; command process exits.
- [ ] Explicit serve/watch/follow/agent connector start/stop lifecycle and scope tests.
- [ ] CLI workspace create/list/use, ask, runs list/watch, run show/logs/follow/cancel, notes/comments.
- [ ] Durable request/stage progress and pending/error/waiting reasons in GUI/CLI.
- [ ] Immutable source/notebook/script/config/input/output/evaluation bundle.
- [ ] Renderer with protected CONFIG/INSTALL/RUN/RESULT cell IDs/hashes; agents edit allowed Python modules.
- [ ] Training/ETC selector, subtype-specific schemas/resources, strict competition result validation.
- [ ] Real bounded preflight on matching environment; failed preflight blocks main run, scope preserved.
- [ ] Full recipe checkpoint save/restore, atomic write/hash/durable copy/retention; kill-recovery acceptance.
- [ ] Local subprocess runner with timeout; processing without a metric is supported.
- [ ] Agent jobs do not block monitor/cancel/API; bounded I/O tasks.
- [ ] Incremental log/metrics, freshness, evidence-based ETA.
- [ ] Validate collected outputs before success; missing/malformed manifests are errors.
- [ ] Cancel ack distinct from termination; completion race and restart acceptance.
- [ ] History/comments/code/diff/output/report available in both GUI and CLI.
- [ ] Bounded poll/watch/tail, inactive-tab pause; remove SSE/event broadcast dependencies.
- [ ] Measure feedback and local p95 response under team workload; record actual latency.
- [ ] Real local end-to-end through API/CLI; frontend build and browser smoke pass.

Acceptance: CLI-created real local job appears in GUI, yields verified artifacts/report and survives
restart. Also test malformed output/cancellation. Fixture agent text does not satisfy M4.

## M3 — Kaggle and accounts

- [ ] Narrow execution/inventory contracts, actual Local/Kaggle adapters; no empty future providers.
- [ ] Legacy account/auth/quota/session reuse; snapshot + async refresh and explicit errors.
- [ ] Fixed account grant, pinned bundle, exact kernel/version/session handle.
- [ ] Persist intent before launch; reconcile uncertain submission, never blindly retry.
- [ ] Query exact/historical terminal state, never infer from active-list absence.
- [ ] Verify cancel, collect logs/outputs/telemetry without requiring localhost callbacks.
- [ ] Recover after offline coordinator without duplicate submission.
- [ ] Account GUI parity and CLI list/refresh/recovery; no secrets in responses/errors.
- [ ] Default MCP 7 tools; bounded cursor log section/get_log compatibility; legacy entrypoints until parity.
- [ ] SQLite delta log ingestion, replay/repeated-lines/rotation/gap/restart/multi-reader/flood tests.
- [ ] No 30-second log read or synchronous status on GET; bounded reusable upstream collector.
- [ ] KRun-style project packaging, per-child account credentials, exact handle and outputs validated.
- [ ] Measure refresh/submit/status latency before/after real upstream operations.
- [ ] Contract suite plus authorized credentialed smoke run/cancel/collect.
- [ ] Record legacy test_sessions.py and test_proxy_pool.py results.

**G1 manual:** owner supplies credential, allowed data/competition/quota and smoke authorization/policy.
Stop dependent external training if missing; continue independent local work. Never touch unrelated sessions.

## M4 — research from a real request

- [ ] One Research coordinator: validated plan, code prepare/check, evidence-based analysis.
- [ ] AgentRuntime adapters for ACP/headless CLI/API; scope/capability/permission/timeout/session tests.
- [ ] Two different actual agent CLIs tested; member-local connector accepts only authorized jobs.
- [ ] Inject actual LLM/source/code tools via narrow contracts; separate checkout and diff/revision.
- [ ] Persist context/stage progress; safely resume after app restart.
- [ ] Pin baseline/data/evaluation/scope before launch.
- [ ] Owner policy: provider/accounts, token, run count, timeout, bounded repairs.
- [ ] WAITING_USER has missing item/action; no fake provider success or fabricated metric.
- [ ] Report records code/data/evaluation/launcher/metric/notes; comparability verdict required.
- [ ] Real ablation edits code, passes checks, runs within policy and produces measured report.
- [ ] Processing-only request validates outputs without inventing a score.

**G2 manual:** owner selects model endpoint/credentials, budget/autonomy, baseline/data/evaluation.
LLM fixtures do not validate arbitrary ideas. G1 provider policy still applies.

## M5 — team and maintenance

- [ ] Shared Tailscale identity + owner/member/viewer/workspace/account grants, no owner fallback/actor spoof.
- [ ] Tailnet only app TCP 443, no broader grant; shared local execution owner-only until OS policy gate.
- [ ] Loopback-only bind, Host/Origin, missing/tagged-device identity cases tested.
- [ ] GUI/CLI on second member device record that member as launcher/comment author.
- [ ] Remove old OAuth/session/RBAC code after replacement auth passes.
- [ ] Health view for scheduler/job/account failures and freshness, redacted logs.
- [ ] Backup actual DB + artifact manifest with workspace writes/jobs quiesced.
- [ ] Integrity/hash checks, restore into clean directory, real restart acceptance.
- [ ] Markdown export works locally; optional GitHub push preserves evidence on outage/no grant.
- [ ] Backend W&B history/summary/artifacts reader with cursor overlap/sparse metric/stale-cache tests.
- [ ] Notion competition data source, same IDs/notes/comments/metadata and collapsed delta log batches.
- [ ] Durable sync versions/cursors, author mapping/conflicts, offline/restart and ambiguous write recovery.
- [ ] 429/plan/payload errors surfaced; Notion/W&B outage does not block execution/cancellation.
- [ ] Authorized real Notion/W&B integration checks after owner grants; no secret in browser/exports.
- [ ] Operator docs: setup/start/stop, CLI watch/follow, policy, troubleshooting, backup/restore.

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

M1 is implemented and verified as a local persistence/app-lifecycle checkpoint. M2 local notebook execution and CLI,
M3 real Kaggle/provider execution, M4 research agents, and live team-access setup remain incomplete. The accepted
architecture contains these targets; no provider success, notebook execution, or real team OAuth acceptance is claimed.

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
