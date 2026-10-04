# Runtime, collaboration and agent contracts — revision 4

Status: proposal responding to owner requirements on 2026-09-30; not an implementation claim.
Keep one coordinator app, local SQLite per competition, and four application modules.
Owner confirmed Notion paid/education is available. No new rented service is required by this design.

## 1. Project-scoped CLI

Install platform dependencies in a project venv; do not install a global command, edit the user/machine
PATH, write PowerShell profiles, register a Windows service or autostart a daemon.
Baseline invocation: `.\.venv\Scripts\python.exe -m agent_platform.apps.cli ...`.
A project `enter.ps1` may activate the venv and define `ailab` only in that shell; `exit.ps1` restores
only values changed by activation. Never overwrite unrelated environment variables.
No implicit parent-directory project discovery: require the selected project/config or `--project`.
Resolve workspace and artifact paths within that project. Per-project config holds API URL and default
workspace, not credentials. Explicit `ailab serve` starts the coordinator in foreground; Ctrl+C stops it.
CLI commands start, call API, exit. Only `--watch`, `--follow` or explicitly attached agents stay running.
Closing a watcher does not cancel remote training. Global command availability itself does not consume
RAM; the active processes do. This scoped design addresses both discoverability and process lifetime.

## 2. Tailscale and limits on access to the owner PC

Team devices and coordinator join a private tailnet. Serve publishes the loopback app as a private
HTTPS URL, e.g. `https://<pc>.<tailnet>.ts.net`; no router port forwarding or public dashboard.
Members open that URL in GUI or configure it in their project CLI. Owner explicitly starts/stops app;
Tailscale networking alone does not run the app, GPU jobs or agent processes.
Serve inserts user identity headers; app listens only on localhost, shared mode denies absent/unknown
identity and never falls back to local owner. Solo local mode cannot be exposed through the team URL.

Three distinct controls:

1. Network: replace any broad allow-all policy; grant allowed team users only TCP 443 to the coordinator.
   Grants combine by union: a restrictive rule does not cancel an existing broader grant. Do not grant
   SSH/RDP/SMB, subnet routing, exit-node access or other coordinator ports to members.
2. Application: owner/member/viewer with a small workspace membership table and allowed account refs.
   Viewer reads permitted workspaces. Member submits within allocated limits, adds notes/comments,
   cancels own runs. Owner manages credentials, budgets, members, backup/restore and other members' runs.
   File/output endpoints check workspace membership and paths; no arbitrary filesystem/shell endpoint.
3. Execution: being allowed to open dashboard is not permission to run arbitrary Python on owner PC.
   Member agent CLI can run on that member's own PC and send a reviewed bundle/diff to coordinator.
   Shared-mode local execution is owner-only by default. Enabling other members' code locally requires
   an explicit policy and separate restricted OS identity/filesystem permissions. A subprocess/cwd,
   virtualenv or Python path check is not an OS sandbox. No claim of host isolation without this gate.

Frontend cannot enforce permissions by hiding buttons; every API/job execution checks actor and policy.
Coordinator admin can still access its local files/credentials; this is the deployment trust boundary.
Tailnet revocation and app membership revocation are separate, both visible to owner.
Host/Origin checks apply to browser writes; normal CLI calls use verified identity and no spoofed actor.
Sources: [Serve](https://tailscale.com/docs/features/tailscale-serve#identity-headers),
[grants syntax and union semantics](https://tailscale.com/docs/reference/syntax/grants).

## 3. NotebookEnv and actual capabilities

`NotebookEnv` is a narrow Python Protocol/base contract in ports; scheduler depends on this type only.
Concrete implementations are composed in bootstrap; no Kaggle/Colab/vendor switch in application.
Common methods: submit immutable bundle, query exact attempt status, read log changes, request cancel,
and collect outputs. A handle includes fixed account, kernel/version/session/process identity.
Concrete target contract (types live in domain/ports; declarations contain no vendor code):

```text
submit(run_spec, bundle) -> LaunchReceipt
inspect(handle) -> RunObservation
pull_logs(handle, source_cursor, limit) -> LogDelta
request_cancel(handle) -> CancellationReceipt
collect(handle, destination) -> OutputManifest
```

Receipts/observations distinguish acknowledgement, uncertain outcome and verified terminal state.
LogDelta carries next cursor, source generation, observed_at and gap/replay metadata. Only bootstrap
maps an environment profile to a concrete adapter; contract tests validate substitutability.
Capabilities declare automated launch, incremental logs, checkpoint access while active, supported
hardware and resume compatibility. Account inventory and paid provisioning are separate contracts;
do not make every environment pretend to rent machines or save arbitrary framework checkpoints.

Checkpoint creation belongs to the workload/harness, not a generic environment magic method.
Env/transport exposes reachable output/checkpoint references; migration consumes those via contracts.
Implement only real Local/Kaggle initially. SSH follows a real host. Colab manual import/export is a
bridge, not a fake automatic NotebookEnv. Automated Colab adapter is admitted only after supported
launch/status/cancel/output semantics are proven. Free managed Colab restricts remote SSH/control and
UI bypass, so free Colab is not promised as an unattended migration destination.
[Colab FAQ](https://research.google.com/colaboratory/faq.html).

## 4. Template-generated notebook, source in a Python project

Use the owner's four-cell structure as a stable generated launcher, with stable cell IDs/tags:

1. CONFIG: validated RunSpec/config, mode/type, data/eval scope, seed, resume URI, preflight limits.
2. INSTALL: deterministic install from pinned dependency manifest/lock; use available environment
   packages/wheels when offline. Record Python/framework/CUDA versions; no unbounded pip upgrade.
3. RUN: import the packaged project's entrypoint and call the protected execution harness.
4. RESULT: validate/write the versioned result manifest, artifact refs and final report metadata.

Agents edit allowed workload modules and validated config fields, proposing dependency changes through
the manifest. Agents cannot rewrite the launcher, credentials, logging/checkpoint transport or result
emitter. Re-render the four-cell notebook from template on each run; validate cell IDs/hashes before
launch. This is structural consistency, not security isolation of arbitrary Python in the main workload.

This keeps model implementation/testable modules outside enormous notebook cells and allows EDA/processing
logic to be extended. Use a protected runner to record exception diagnostics even if a notebook cell
fails. A hard kill may prevent later cells/finalization; only previously durable checkpoints are reliable.

Common result envelope: schema_version, workspace/experiment/run/logical_run IDs, notebook_type, task_kind,
source/data/config refs, terminal outcome, durations, artifacts, measurements and error diagnostics.
Training payload uses the competition's registered EvaluationSpec/schema: metric/version/direction,
dataset/split/scope, seed and synthetic-data policy. ETC payload uses a selected task-specific schema
(EDA report/tables, processed dataset + checks, test report), not a fake training score.
Version the schema; schema mismatch fails collection. Custom schemas belong to workspace configuration.

## 5. Training / ETC and preflight

Expose `Notebook Type: Training | ETC` in GUI and CLI; ETC selects `EDA | Processing | Testing | Other`.
Both follow durable run lifecycle, but requirements/policy differ. Training may request accelerator,
metrics and checkpoint/resume. ETC defaults CPU, finite output/time/size limits, with optional metrics.
Do not infer training purely from a prompt. Do not make ETC wait for a GPU lease it does not need.
Long local jobs use execution subprocesses and a concurrency limit; monitor/cancel retains I/O capacity.
Rate-limit/batch log and external sync work so a noisy EDA script cannot block monitoring other runs.

Preflight defaults ON for new/changed training configs; owner can select OFF with a visible reason.
Static preparation/dry-run checks packaging/schema/paths but does not test code on the remote hardware.
Runtime preflight runs a small subset on the chosen compatible environment using the same code/deps:
import/data batch, forward/backward, optimizer step, validation batch, checkpoint save/load, output schema.
Limit steps/time/input, and separately record preflight scope/metrics. Parent job queues full run only
after preflight passes. Failure releases resource and shows the failed cell/traceback with bounded repair.
Checkpoint save/load is included when training declares resume support. For ETC use a task-specific
small-input check; do not require backward/optimizer operations.
Passing preflight reduces risk; it does not prove all future samples/epochs/memory sizes will succeed.
Reuse a preflight verdict only for matching source, dependencies, config, data and environment fingerprint.

## 6. Full checkpoints and migration

For a resumable training recipe save model, optimizer, scheduler, AMP scaler, global step/epoch,
RNG state (Python/NumPy/framework/accelerators), sampler/dataloader position where supported,
config/code/data/eval references and format/environment version. Checkpoint at a safe optimizer-step
boundary; unsupported exact dataloader replay must be reported. Inference weights alone are a warm start,
not full training resume. Checkpoint writers are recipe/framework-specific; no universal serializer.

Atomic local write (temporary file + rename) → checksum/manifest → periodic external durable copy →
verify uploaded version/hash → mark checkpoint available in SQLite. Keep latest and best, enforce
retention/storage budget. DB/Notion store refs/hash/step/age, not checkpoint blobs.
Possible durable target is W&B Artifacts if owner grants sufficient storage, or existing team storage.
Kaggle working directory alone is not accepted as cross-environment backup while a run is active;
adapter must demonstrate how a running checkpoint is reachable from the selected destination.
No notebook assumes it can reach the coordinator's private localhost API.

Migration is `resume from a durable checkpoint`, not moving a live Python/GPU process:

1. Predict deadline/quota risk with a safety margin; or react to provider termination using last copy.
2. Request safe checkpoint; verify durable copy. If source is still alive, stop it and verify termination.
3. Select a destination already authorized for that member/experiment, with compatible data/deps/hardware
   and budget. Never rent automatically or rotate account identity to bypass provider limits.
4. Create a new run/attempt with new ID and immutable destination account/handle; relate by
   logical_run_id, parent_run_id and resume_checkpoint. Do not change source run's submitted identity.
5. Download/verify checkpoint, run resume preflight, continue steps and preserve attempt history.

If termination is unverified, default WAITING_USER rather than running two writable continuations.
Unexpected kill loses work since last durable checkpoint; mark rollback step/time, not zero-loss.
Destination runtime/hardware changes may prevent identical numerical results; record comparability.
Cannot migrate an arbitrary non-resumable notebook without modifying its training loop.
ETC supports restart or explicit resumable data stages only when its recipe declares them.
Source: [PyTorch general checkpoint](https://docs.pytorch.org/tutorials/recipes/recipes/saving_and_loading_a_general_checkpoint.html).

## 7. W&B in the core GUI

Notebook SDK sends metrics/checkpoint artifacts to the configured W&B project. Inject credentials through
the environment's supported secret mechanism, never notebook cells/source bundles/logs. Remote telemetry
and durable checkpoint upload require permitted outbound network access; offline runs retain metrics in
outputs for later collection and cannot promise live external checkpoint availability.
An optional owner-controlled backend reader binds one exact local run to an immutable W&B
`entity/project/run_id` reference. Set `AGENT_WANDB_READER_ENABLED=true` and provide the server-only
`AGENT_WANDB_API_KEY` only when the owner has explicitly enabled this read path. The flag defaults off;
disabled cached reads do no SDK import or process launch. Install the optional, exact-pinned dependency
with `python -m pip install -r requirements-wandb.txt`. Refresh is an explicit owner request; normal API
reads use only the selected workspace's SQLite cache. The browser never receives a W&B key or chooses an
endpoint, executable, or credential reference.
The cached run response is a bounded preview: up to 500 newest history points, 1,000 summary values, and
100 artifact metadata rows. `history_truncated`, `summary_truncated`, and `artifacts_truncated` describe
those response windows; the complete cache remains in SQLite, and these flags are separate from the remote
history-completion and artifact-continuation cursors. The run-detail GUI pages locally cached history per
metric with an exclusive step cursor and bounded older/newer pages. This cache-only navigation makes no W&B
request; local preview truncation is shown separately from remote history/artifact continuation. Real W&B
project/key acceptance has not been performed, so the reader remains disabled by default and M5 stays open.

The coordinator launches the pinned SDK only in a disposable child process with a hard deadline and
whole-process cleanup. Complete sparse history uses `keys=None` and bounded raw step-range pages with
overlap/upsert; sampled history is not presented as complete. Summary/history store finite numeric values
only. Artifact reads keep one bounded page of allowlisted metadata and never download artifact files or
persist signed URLs. A successful page batch and its cursor commit atomically; a timeout, rate limit,
invalid response, or interruption preserves the previous cache/cursor and records a fixed safe category.
W&B status remains telemetry only: local run/provider lifecycle is authoritative for execution success,
failure, timeout, or cancellation.

Read history incrementally using min_step with overlap, dedup by attempt/metric/step, and bounded pages.
Sparse metrics logged at different steps must be queried separately or without an all-keys intersection.
Disable stale history cache where needed and explicitly refresh live runs; bound chart samples for GUI,
keep raw metrics where retention allows. Poll at a modest interval, sync final summary on termination.
Use separate W&B runs grouped by logical_run_id for different attempts; avoid two concurrent writers to
one W&B run. Display source/sync age/error and keep local result manifest usable during a W&B outage.
[W&B public Run API](https://docs.wandb.ai/models/ref/python/public-api/run).

## 8. Delta logs and bounded ingestion

Current legacy get_session_logs defaults wait_seconds=30, opens a fresh replaying SSE stream and then
queries status with up to 20-second timeout. Its blocking readline can exceed the intended collection
deadline. It also guesses possibly_hung from no new log, which is not a valid lifecycle verdict.
KRun's monitor avoids displaying unchanged text but still fetches all logs and rewrites logs.txt per poll.

Target: one bounded background collector per exact active attempt, connection reuse where supported,
separate connect/read/deadline controls and capped buffers. HTTP/CLI/MCP log reads consume SQLite only:
`get_log(run_id, cursor, limit)` → entries, next_cursor, has_more, observed_at, gap/reset metadata.
Opening a log panel never creates another upstream collector; each user keeps an independent cursor.
Persist redacted records as log_chunks(run_id, seq, source_cursor, text, observed_at) plus a source
watermark in the same short transaction. SQLite cursors survive coordinator restart.

Prefer provider event IDs/offsets. If provider only returns a full snapshot, compare its verified prefix
against stored position; upstream transfer may still be full. If a stream replays partial history without
stable IDs, use explicit gap/possible-duplicate metadata and reconciliation, not content-hash deletion of
all repeated lines (repeated training messages are legitimate). Rotation is a new source generation.
Do not claim network delta for an endpoint that has not demonstrated cursor/resume semantics.
Retain source session/version/account identity and stop old collector on terminal/migration.

Notion gets redacted delta batches inside a Logs toggle, code blocks split within API limits; default
collapsed presentation, full log available from GUI/CLI. Notion expansion state is a client UI choice,
not something backend can enforce persistently. Log truncation/retention must be shown explicitly.
No log is silently dropped to make ingestion fast; pressure writes a visible gap/overflow reason.

## 9. SQLite + Notion as one workspace with two views

One Notion data source per competition with stable IDs/links, grouped logical runs and attempt history.
SQLite is the authoritative execution store. GUI includes the synced notes/comments/idea fields;
Notion page carries idea/baseline/scope/launcher/status/metric/checkpoint/report/code links and logs.
Navigation uses stable run/page IDs and Open in Notion / Open live run links. Do not rely on iframe
embedding private Notion pages/auth to implement core team functionality.

Field ownership:

| Field | Canonical writer | Sync |
|---|---|---|
| Run IDs, state, metrics, code/eval/checkpoint refs, original launcher | Platform | SQLite → Notion |
| Idea description, notes, tags, discussion | Team | Explicit conflict-aware import/export |
| Run/cancel/resume commands | Platform API | Not triggered by arbitrary Notion property edits |

Notion edits to managed machine fields are ignored/restored with visible sync notice; Notion property
labels are not a security boundary or assumed per-property permission enforcement. Map Notion author IDs
to team identities; unrecognized authors cannot gain runner/owner rights. Comments exported by an
integration are bot-authored in Notion, so preserve the original team author as structured attribution.
Read/create comment capabilities are checked during integration setup.

Scheduler jobs implement targeted Notion sync with per-run desired_version/ack_version and log cursor,
known page/block IDs and last_error. This is a small durable sync mechanism in SQLite, no new broker or
general integration framework. Coalesce status updates and logs, respect rate/size/plan limits and
Retry-After; sync failure never blocks execution. Record ambiguous create/append, inspect remote IDs/
batch markers before retrying to avoid duplicate pages/logs. Concurrent human edits keep both revisions
and display a conflict; do not silently overwrite whichever arrives last.

Use outbound polling initially (~60 seconds/configurable, recent edits with overlap) because Notion
webhooks require a public HTTPS endpoint; private Tailscale Serve alone is not a reachable webhook target.
Refresh-now is a bounded job. PC offline means notes can change in Notion; reconcile on next startup.
UI shows sync age, queued changes/conflicts and remote failures. Run launch remains governed by API policy.

Owner has paid/education Notion: verify actual workspace plan at setup; no 1,000-block Free-team assumption.
API still limits request rate, rich-text sizes and payloads; batch log chunks rather than one block per line.
If plan/access changes, surface integration error and retain data locally. Do not buy a plan automatically.
Sources: [limits](https://developers.notion.com/reference/request-limits),
[workspace limits](https://developers.notion.com/reference/workspace-block-limits),
[webhooks need public URL](https://developers.notion.com/reference/webhooks).

## 10. Bring your own agent CLI

Research depends on AgentRuntime: task/context in, streaming progress/tool-permission events, proposed
patch/artifacts/result out, cancellation/timeout/session identity. Planner/Coder/Analyst are roles,
not fixed vendor processes. Roles can use different registered runtimes; one active coding job initially
keeps resource use small. A direct model API is also an adapter, not the only way to use agents.

Prefer ACP stdio for compatible local CLIs; JSON-RPC provides session/capability/permission semantics.
For other CLIs, use an adapter with approved executable/argv, headless structured output parsing,
timeout/cancellation/process-group handling and output validation. Do not shell-eval commands uploaded
by members. CLI version/capability probe and contract tests are required; purely interactive CLI gets a
human bridge instead of a fake automated adapter. Usage unreported by CLI is marked unknown; enforce
time/job/budget bounds that can be observed, not imaginary token accounting.

Two deployments: owner-approved installed profiles on coordinator, started only for a job; or an
explicitly started member connector on that member PC that claims authorized research jobs over the
team API and returns restricted diffs/artifacts. The latter uses member-local CLI auth and gives no
shell access to coordinator. Job result revalidation and fixed original requested_by are mandatory.
Remote ACP transport is still evolving; member connector can use the existing HTTP API rather than
assume complete remote ACP standardization. No always-on fleet or second scheduler is needed.

Projects reviewed on 2026-09-30:

| Project | What it provides | Fit for this repo |
|---|---|---|
| [ACP](https://github.com/agentclientprotocol/agent-client-protocol) + official Python SDK | Standard coding-agent communication, local stdio | Recommended boundary, not a complete multi-agent scheduler |
| [Agent Orchestrator](https://github.com/Untrivial-ai/agent-orchestrator) | Agent sessions/workspaces, orchestration and operational UI | Learn isolation/session/dispatch patterns; whole desktop/cloud daemon stack exceeds baseline |
| [Vibe Kanban](https://github.com/BloopAI/vibe-kanban) | Multi-agent workspace/diff/board UI | Useful reference; README announces sunsetting, so do not adopt as long-term core dependency |

ACP [agent list](https://agentclientprotocol.com/get-started/agents) lists compatible agents/adapters;
native capability still must be checked for the installed version. Do not promise any arbitrary CLI
will work with zero adapter. Keep a runtime registration mapping, not a generic agent workflow framework.

## 11. KRun review and Kaggle migration

Reference: [KRun](https://github.com/nhminh107/KRun-PyProjectOnKaggle), reviewed commit
`dc11a462152808e3e139c5f704b2bdb466835f5f`, MIT. Attribution/license required for code reuse.
Read source, did not install it globally or run a Kaggle job.

Reuse/reference: Python project bundle, arbitrary script/module entrypoint, pinned requirements,
private per-job kernel/package dataset, safe output paths, immutable archive checksum, preserving
executed notebook even on cell failure, persist intent and do not auto-retry submit.
Use a generated four-cell notebook wrapper around the bundled project for our notebook contract.
Package upload/dataset processing is an async job phase; show it separately from GPU queue/training.
Exclude credentials/profiles/venvs/Git state, limit package size, clean retained package datasets only
under owner retention policy. Packaging dry-run is not runtime preflight.

KRun is not a complete replacement for Accounts/Runs:

- KaggleClient calls official CLI subprocesses and inherits process env/standard credential location;
  our multi-account adapter needs explicit per-child credentials/config, no global os.environ swapping.
- Status/log/output identify kernel ref, not an exact session/version contract. Its per-job unique slug
  helps, but our handle must preserve exact IDs and reconcile response loss.
- Monitor still retrieves full logs, has 120-second subprocess timeout, and updates logs.txt wholesale.
  This does not establish web-like latency or network delta for our GUI.
- Checkpoint folder collection is not full-state creation, periodic backup or cross-provider migration.
- Download success does not validate the competition result schema/checkpoint completeness.
- Account auth/quota/interactive session/recovery and verified cancel parity remain necessary.

Replace execution packaging/transport in tested slices behind KaggleEnv, preserving working legacy
account/browser functions until parity. Prefer per-account reused SDK/client for frequent status/log
calls rather than starting a new Kaggle CLI for every read. Browser only where API lacks the needed
account feature. Measure provider timings independently from fast cached UI reads.

### 11.1 Kernel read transport (measured on the live API, 2026-10-04)

The kernel read operations are REST paths under `https://www.kaggle.com/api/v1`, called with GET and
query parameters: `/kernels/pull`, `/kernels/status`, `/kernels/output` and
`/kernels/sessions/{kernel_session_id}/logs/stream`. The generated `kagglesdk` `KaggleHttpClient`
cannot reach them: `call()` always POSTs to `https://api.kaggle.com/v1/{service}/{method}` and ignores
the endpoint each request class declares. `SaveKernel` is served on that RPC surface, which is why a
launch succeeds while every slug-keyed read answers HTTP 404 — including for kernels that plainly
exist and are owned by the calling account.

- Do not send `version_label` to these reads. They answer for the current version, and a label is
  rejected outright with `Kernel version with label '<n>' not found.` Pin a version by comparing
  `currentVersionNumber` from `/kernels/pull` against the intended version and refusing a mismatch.
- The `/kernels/pull` projection reports `metadata.author` as a display name, never the account
  handle. Pin the owning account from the canonical `metadata.ref` (`owner/slug`) instead.
- `/kernels/status` answers a lowercase state (`complete`), which the adapter normalises before use.

## 12. UI implementation target

Integrated resource/account view inside one dashboard, no separate daily account-manager app.
Three main pages: Experiments, Resources, Settings. Workspace selector, shallow run detail with
metrics/chart/notebook/template/preflight/checkpoint/resume/notes, collapsed logs and team discussion.
Desktop-first graphite canvas, muted mint primary actions, Geist/Geist Mono typography and a light
theme toggle. Use a compact chart/inspector/list layout, a sticky sidebar and clear evaluation scope.
Official control/icon assets stay local. Mobile polish is outside the current owner-requested slice.
Every action pending immediately, duplicate disabled, retry/error inline; last-observed/sync status clear.
Notebook Type and preflight visible before submit; ETC-specific fields shown only after selecting ETC.
UI prototype uses labelled illustrative data, no claim of live provider/Notion/W&B success.

## 13. Gates and acceptance

- No global install/background launch from project setup; verify shell/path untouched after deactivate.
- Verify viewer/member/workspace/account permissions via API and cross-device CLI, deny other PC ports.
- Real preflight/training/ETC and failure output tests; template validation rejects unauthorized cells.
- Full checkpoint save/restore equality test (same recipe/environment), durable-copy corruption test,
  killed-source recovery, migration termination ambiguity, fixed account per attempt.
- Delta ingestion tests with actual temporary SQLite: replay, repeated lines, independent cursors,
  rotation/gap, restart, floods, bounded read time; credentialed Kaggle stream smoke before latency claims.
- W&B history fixtures and authorized real run; sparse metrics, overlap and stale-cache handling.
- Notion fixtures and authorized space: author mapping, conflicts, batching, 429, uncertain writes,
  restart/offline import; integration outage does not stall monitor/cancel.
- At least two different real agent CLIs pass lifecycle/result/permission tests, after members provide
  installed version/login. Fixture agents do not count as live compatibility.
- Human steps: Tailscale login/policy/Serve, workspace roles, Notion integration/page/comment grants,
  W&B credentials/storage, Kaggle login/data/quota/preflight authorization, agent CLI login/profiles,
  optional restricted Windows execution identity, paid destination budget if selected.
Finish independent code/docs/tests first; stop only work depending on a missing human gate.
