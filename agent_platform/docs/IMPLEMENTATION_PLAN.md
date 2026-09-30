# Accepted architecture implementation checklist

Owner-approved target: [ARCHITECTURE_PROPOSAL.md](ARCHITECTURE_PROPOSAL.md), 2026-09-30.
No calendar estimates. Complete the next dependency-ready task, validate it, record evidence,
then continue. A partial checklist is not a completed checkpoint.

## M0 — shared target

- [x] Architecture reviewed and accepted by the owner.
- [x] Python contracts/adapters selected instead of C++ headers/implementations.
- [x] Canonical architecture, root README and agent implementation rules established.
- [ ] Architecture/checklist published to the existing PR; tracking issue linked.
- [ ] Record the first competition's baseline repository, data and evaluation protocol (needed M4).

## M1 — durable workspace foundation

Implement persistence before a new run path. Preserve domain/application contracts where their
semantics are correct; correct contract direction and transaction semantics where necessary.

- [ ] Move composition root outside application; contract DTOs must not depend on application.
- [ ] Configure PostgreSQL by environment, without committing secrets.
- [ ] Catalog migrations: workspace directory, provisioning state, identity/grants schema.
- [ ] Separate physical workspace DB provisioning; safe generated DB identifiers; bounded pools.
- [ ] Workspace migrations: experiments, runs, comments, events and durable jobs.
- [ ] Workspace-scoped repositories and UnitOfWork; unknown workspace fails before DB routing.
- [ ] Run/job/event enqueue is atomic; DB exception rolls the entire change back.
- [ ] Durable job claim/lease/ack/retry/dead-letter; stale claimant cannot acknowledge a new lease.
- [ ] Optimistic write checks/row locks prevent poll/heartbeat/cancel lost updates.
- [ ] Idempotency keys return the same run and reject reuse with conflicting intent.
- [ ] Active experiment specs freeze; rerun gets a new run ID.
- [ ] API reads/writes persist across runtime restart; tenant isolation is tested against two DBs.
- [ ] Dedicated worker entrypoint; API startup does not launch the scheduler.
- [ ] SSE history/reconnect cursor; authentication enforced before workspace access.
- [ ] Local single-user development identity is explicit and loopback-only.
- [ ] Team GitHub OAuth sessions/RBAC, actor derived from identity and not client payload.
- [ ] Real PostgreSQL integration suite, rollback/isolation/lease/restart tests pass locally.

Manual gates:

- **G1: PostgreSQL runtime.** If installed Docker/PostgreSQL cannot start in the authorized scope,
  owner enables the local engine/virtualization or supplies a dedicated local PostgreSQL endpoint.
  Do not switch to SQLite or declare persistence validated through memory tests.
- **G2: shared login.** Owner creates OAuth client/callback and selects team access policy before
  real shared login validation. Local development remains clearly identified as single-user.

## M2 — local execution vertical slice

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
- Initial infrastructure inspection: Docker CLI installed; Linux engine pipe unavailable.
- No checkpoint requiring real provider credentials or paid compute has been executed.
- Update this section after each verified slice with commands/results and the next blocking gate.
