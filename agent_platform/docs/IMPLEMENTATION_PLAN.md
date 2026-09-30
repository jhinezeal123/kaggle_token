# Accepted architecture implementation checklist

Owner-approved target: [ARCHITECTURE_PROPOSAL.md](ARCHITECTURE_PROPOSAL.md), 2026-09-30.
No calendar estimates. Complete the next dependency-ready task, validate it, record evidence,
then continue. A partial checklist is not a completed checkpoint.

## M0 — shared target

- [x] Architecture reviewed and accepted by the owner.
- [x] Python contracts/adapters selected instead of C++ headers/implementations.
- [x] Canonical architecture, root README and agent implementation rules established.
- [x] Architecture/checklist published to [PR #1](https://github.com/jhinezeal123/kaggle_token/pull/1);
      shared objective [issue #2](https://github.com/jhinezeal123/kaggle_token/issues/2).

## M1 — durable workspace foundation

Implement persistence before a new run path. Preserve domain/application contracts where their
semantics are correct; correct contract direction and transaction semantics where necessary.

- [x] Move composition root outside application; contract DTOs must not depend on application.
- [x] Configure PostgreSQL by environment, without committing secrets.
- [x] Catalog migrations: workspace directory, provisioning state, identity/grants schema.
- [x] Separate physical workspace DB provisioning; safe generated DB identifiers; bounded pools.
- [x] Workspace migrations: experiments, runs, comments, events and durable jobs.
- [x] Workspace-scoped repositories and UnitOfWork; unknown workspace fails before DB routing.
- [x] Run/job/event enqueue is atomic; DB exception rolls the entire change back.
- [x] Durable job claim/lease/ack/retry/dead-letter; stale claimant cannot acknowledge a new lease.
- [x] Optimistic write checks reject stale updates; snapshot/freeze version mismatch rolls launch back.
- [x] Idempotency keys return the same run and reject reuse with conflicting intent, including races.
- [x] Active experiment specs freeze; rerun gets a new run ID.
- [x] API reads/writes persist across runtime restart; tenant isolation is tested against two DBs.
- [x] API startup does not launch a scheduler or call Kaggle/browser/provider SDKs.
- [x] SSE history/reconnect cursor; authentication enforced before workspace access.
- [x] Local single-user development identity is explicit and loopback-only.
- [x] GitHub OAuth session/RBAC implementation and HTTP transport tests; server derives actor.
- [ ] **G2:** validate real GitHub login on the chosen shared HTTPS origin with owner-created OAuth App.
- [x] Real PostgreSQL integration suite, rollback/isolation/lease/restart tests pass locally.

M1 remains **IN PROGRESS / WAITING_USER at G2**. Queue intent persistence does not imply execution.
Dedicated worker dispatch belongs to the M2 execution slice; the draft worker/provider adapter
must not be enabled before its submission/cancellation/collection semantics are corrected.

Manual gates:

- **G1: PostgreSQL runtime.** If installed Docker/PostgreSQL cannot start in the authorized scope,
  owner enables the local engine/virtualization or supplies a dedicated local PostgreSQL endpoint.
  Do not switch to SQLite or declare persistence validated through memory tests.
- **G2: shared login.** Owner creates OAuth client/callback and selects team access policy before
  real shared login validation. Local development remains clearly identified as single-user.
  Prepared instructions and live acceptance checklist: [TEAM_LOGIN_SETUP.md](TEAM_LOGIN_SETUP.md).

## M2 — local execution vertical slice

- [ ] Dedicated worker entrypoint uses the durable queue with bounded executors and lease renewal.
- [ ] Versioned immutable RunBundle: source, entrypoint, environment, inputs, evaluation, outputs.
- [ ] Local notebook/script runner uses a separate execution process and explicit timeout.
- [ ] Run phases: queued/submitting/remote queued/running/collecting/terminal; freshness separate.
- [ ] Telemetry spool/JSON-lines, progress and measured ETA; missing signal does not prove hung.
- [ ] Executed notebook/log/result artifacts collected with hashes and retention metadata.
- [ ] Cancellation verified; completion race and worker restart do not duplicate execution.
- [ ] Missing/malformed outputs give explicit collection errors, never fabricated metrics.
- [ ] Results/report generated from measured evidence; comparison checks evaluation compatibility.
- [ ] Workspace creation, run launch/detail/history/comments and artifacts work in GUI.
- [ ] Pending/error feedback and request dedup; upstream work is off the read path.
- [ ] Local end-to-end run survives API/worker restart; frontend build + browser smoke pass.

## M3 — Kaggle parity and recovery

- [ ] Fast account/resource snapshot, auth/quota/session freshness and async refresh operations.
- [ ] Fixed account grant per run, immutable bundle, exact kernel/version/session identity.
- [ ] Exact terminal status query; historical versions are not hidden by active-list filtering.
- [ ] Submission uncertainty reconciliation; no blind retry after lost response.
- [ ] Cancel acknowledgement separate from verified termination.
- [ ] Incremental logs/telemetry/output collection; no callback assumption to local API.
- [ ] Legacy add/login/recovery/account UI parity and latency measurements.
- [ ] Unit contract suite + credentialed smoke run/cancel/collect on allowed Kaggle resources.

**G3 manual:** owner provides token/browser login, dataset/competition access and explicit quota
allocation for a real smoke run. Tests must not cancel existing unrelated sessions.

## M4 — natural-language research

- [ ] Record the first competition's baseline repository, data and evaluation protocol.
- [ ] Durable request/task records and async command acceptance, WAITING_USER with concrete reasons.
- [ ] Coordinator returns validated plan/EvaluationSpec/resource budget.
- [ ] Code agent works in isolated source checkout, stores diff/revision, runs meaningful checks.
- [ ] Tool scopes, model/prompt versions, token accounting, bounded repair and safe resume.
- [ ] Scheduler enforces capability/account grant and preallocated budget before launch.
- [ ] Analyst uses result manifests and comparability verdict; observations distinguished from inference.
- [ ] One real model ablation from baseline is reproducible and reported with artifacts.

**G4 manual:** owner selects LLM endpoint/credentials, baseline model/data/evaluation and approved
budget/autonomy. A canned example is a fixture, not an implementation of arbitrary requests.

## M5 — teamwork and research integrations

- [ ] Git revisions/review links; remote outage does not discard source snapshots.
- [ ] W&B curves/artifact links with platform identity and independent sync state.
- [ ] Integration outbox/retries; Notion is optional completion/report export.
- [ ] Shared comparison/comments/permissions; backup and workspace restore verified.

**G5 manual:** GitHub repository grants, W&B team/project authorization; Notion only if requested.

## M6 — SSH/Vast compute

- [ ] SSH environment runner, allowed hosts, telemetry, checkpoints and resume.
- [ ] ResourceProvisioner independent of execution contract; grant/cost limits and fair scheduling.
- [ ] Export/verify outputs before instance destroy; cleanup failure and ongoing cost visible.
- [ ] Provisioning/cancel/restart contract and real authorized smoke tests.

**G6 manual:** SSH access; Vast billing, rental cap, image and storage policy before paid actions.

## M7 — measured expansion

- [ ] Bounded sweeps/multi-seed comparisons and objective/cost tradeoffs.
- [ ] Historical ETA only for comparable workloads; confidence and age displayed.
- [ ] Fairness/load/failure tests against measured team usage; add infrastructure only for demonstrated need.

**G7 manual:** owner selects search objective and total resource envelope.

## Evidence / current handoff

- Baseline before implementation: existing platform tests `4 passed` (2026-09-30).
- G1 resolved automatically: Docker Desktop started; PostgreSQL 16 Compose service is healthy at local port 55432.
- M1 integration checks use actual PostgreSQL and disposable UUID catalogs/workspace DBs; no skips.
- Backend: `python -m pytest -q agent_platform/tests` — 22 passed (including concurrent idempotency
  and snapshot/freeze race), 2026-09-30. One installed Starlette/httpx deprecation warning.
- Frontend: `npm ci --include=optional` and `npm run build` — passed, Vite 8.3.1 / Node 24.15.0.
  `npm audit --audit-level=high` — 0 reported vulnerabilities. Lockfile is committed.
- Browser: real Edge + built UI + PostgreSQL + separate API process; workspace creation,
  busy/error feedback, SSE updates, cancel acknowledgement, mobile layout and API restart passed.
  Five MCP tools were exercised against the real local API; no provider operation occurred.
  Repeat via `python -m agent_platform.tests.browser_smoke --browser-channel msedge` after setting test DB URL.
- Legacy: `python test_sessions.py` — 30 assertions passed; `python test_proxy_pool.py` — passed.
- CI now runs backend against PostgreSQL and builds frontend in a separate job.
- Current API `/health`: `execution_enabled=false`, `worker_in_api=false`; local mode is single-user.
- Next gate **G2**: owner chooses shared HTTPS origin, registers OAuth App and configures allowed
  GitHub logins/credentials. Live OAuth validation is not counted as passed by fixture tests.
- No checkpoint requiring real provider credentials or paid compute has been executed.
- Do not close M1 or start dependent shared-team validation until G2 is actually verified.
