# Workspace account access (CP2 backend wiring)

Status: CP2 is implemented, committed and accepted for this checkpoint — backend grant storage and
scoped capabilities plus the desktop panel (8 GUI scenarios, 315 checks, 0 failed). Acceptance
evidence, the run history and the recorded evidence limitations are appended to
`IMPLEMENTATION_PLAN.md` in the CP2 section dated 2026-10-03. Global account inventory behaviour is
unchanged, and the shared (Tailscale) mode still has no real two-device proof.

## What this slice is

Shared (**tailscale**) mode used to restrict every private-resource path to the configured
coordinator owner. This slice replaces that blanket restriction for the Kaggle launch path
with explicit per-workspace, per-account grants, and adds a workspace-scoped read so members
and viewers can see exactly what their workspace may use. Member access to local execution,
proposal/local CLI, workload configuration, code creation, private Notion and W&B setup stays
machine-owner-only.

## Composition (production)

`Platform` composes, once:

- `WorkspaceAccountGrantStore(settings.catalog_path)` — durable grants (catalog schema 4, table
  created by the released CP1 storage slice; no schema change here).
- `LaunchAccessPolicy(grants, role_reader, coordinator_actor_id=...)` where `role_reader` is the
  injected `catalog.role(workspace_id, actor_id)`.
- `WorkspaceAccountAccessService(grants, role_reader, catalog.account_snapshots, coordinator_actor_id=..., launch_readiness=...)`.

`coordinator_actor_id(settings)` is one explicit configured actor: `tailscale_actor_id(settings.tailscale_owner_login)`
in tailscale mode, `settings.local_user` otherwise. It is never inferred from a workspace role
or an actor string prefix.

`Platform.workspace(workspace_id)` passes the **same** checker instance to `RunService` and
`RunExecutionService` for every workspace. In tailscale mode no production launch path has a
`None` checker; local and GitHub modes keep the released `launch_access=None` seam.

## HTTP surface

| Route | Who |
| --- | --- |
| `GET /v1/workspaces/{id}/accounts` | any workspace member, viewer included |
| `POST /v1/workspaces/{id}/accounts/{account_ref}/grant` | configured machine owner **and** workspace owner |
| `POST /v1/workspaces/{id}/accounts/{account_ref}/revoke` | configured machine owner **and** workspace owner |
| `GET /v1/accounts`, `/discovery`, `/refresh*` | unchanged: machine owner only |

Administration is refused on actor identity and workspace ownership **before** any catalog
snapshot or provider policy lookup; a denied request performs zero snapshot reads, zero policy
reads and zero writes. `POST` is used so no new CORS method expansion is needed.

## Authorization order on launch and resume

1. workspace membership (`scoped`), 2. replay check (below), 3. application checker
`require_launch(workspace_id, actor, provider, account_ref)`, 4. only then provider policy
(`KaggleLaunchGate.status`), catalog snapshot lookup, source/workload input lookup, experiment
read and any run/job/event write. Resume authorizes on the persisted source intent
(`source.provider`/`source.account_ref`, which cannot change) before checkpoint or policy reads,
and passes that persisted account through to the new run.

Unknown providers keep their existing static 422 denial and never reach the policy. Member
`local` stays coordinator-only.

## Idempotency contract

`RunService.launch` already returns the stored run when the same request key recomputes the same
intent hash, and that replay path runs before its access check. The route uses that authority
rather than a second one:

- a prior run with the same key is compared against the caller-visible intent (actor, experiment,
  provider, exact account, accelerator, and any explicitly supplied non-null `steps`/`seed`/
  `preflight`/`task_subtype` versus the stored immutable `spec_snapshot`). A mismatch is `409`;
  a stored run without an immutable snapshot is refused, never guessed;
- `notes` are deliberately **not** compared against the run row: notes stay mutable through the
  append-note endpoint, so the original intent is validated by the existing RunService intent hash
  over the request body. Appending a note therefore cannot break a legitimate replay, while a
  changed body `notes` value still conflicts through that existing hash;
- knobs the caller omitted or sent as `null` fall back to the stored immutable defaults, so an
  identical retry is never turned into a conflict;
- when the intent matches, the existing `RunService.launch` intent-hash comparison decides the
  outcome using the stored spec, so a replay performs **no new launch, no provider policy read,
  no budget query and no write**, and survives a grant that was revoked in between;
- no parallel request-hash algorithm is introduced, and no request body field is trusted beyond
  the fields the caller legitimately controls;
- keys are per-workspace: a key from another workspace is simply absent here, so nothing about
  the other workspace's run is disclosed;
- a **viewer** POST is refused with `403` as intentional read-only policy (a workspace-scoped
  write route requires a write role), it creates no run, job or event row, and read history and
  scoped reads remain available to the viewer;
- administrative reads are bounded: one grants read and one snapshot read per workspace response,
  with the local launch policy consulted once per granted account only — never for ungranted
  accounts — and never at all on grant, revoke or any write attempt.

## Safe snapshot and capabilities

The scoped read returns only granted accounts, projected through the `AccountSafeSnapshot`
allowlist (`ports/accounts.py`): `account_ref`, `provider`, `state`, `identity_verified`,
`launch_ready`, `alias`, `username`, `observed_at`, `stale`, cached aggregate `quota`,
`active_sessions`, a safe `unavailable_reason` category and `capabilities`. Never included:
credential paths or presence, raw provider/discovery error text, global registry entries,
ungranted account ids, budgets of other accounts, or other-workspace session/notebook identities.

Readiness is derived server-side from membership plus the cached identity plus the injected
local launch policy — no authentication, no network call. It requires a verified, fresh cached
identity with a canonical username; when the cache is missing, stale, unverified, has a
malformed username, or when no local launch policy is configured, the row says so instead of
implying readiness (fail closed).

Cached quota is reported **only** in the canonical production shape the account service writes:
`gpu`/`tpu` hour triples (`used_h`, `remaining_h`, `total_h`), finite, non-negative, bounded and
internally consistent. Any other shape — legacy unit-less counters, unknown accelerators, NaN,
infinity or booleans — is labelled `{"available": false, "unit": "unknown"}` (or an inconsistency
marker) and never converted into hours. `quota_stale` and `sessions_stale` are surfaced from the
cached snapshot; active sessions are reported as an aggregate count only, so no per-session
kernel or notebook identity ever crosses this port.

One workspace-scoped response carries accounts plus **authorization** capabilities, which are
deliberately separate from per-account operational readiness:

| capability | meaning |
| --- | --- |
| `can_admin_accounts` | configured coordinator **and** workspace owner |
| `can_admin_integrations` | configured coordinator **and** workspace owner |
| `can_run_local` | configured coordinator **and** owner/member |
| `can_use_local_agent` | configured coordinator **and** owner/member |
| `can_create_workspace` | configured coordinator (the global route allows the machine owner independently of the selected space) |
| `can_launch_kaggle` | owner/member **and** (configured coordinator **or** the workspace holds grants) |
| `can_edit_workload` | configured coordinator **and** owner/member |
| `can_cancel_own_run` | owner/member |

A viewer therefore gets `false` for every write capability and an empty per-account
`capabilities` list, even when a ready account is granted. Readiness is never folded into a
capability: `can_launch_kaggle` stays true for an authorized writer whose granted account is not
ready, and the reason lives on the account row.

Grants and revocations are idempotent, return the latest durable grant metadata from the store,
and never change a budget, cancel a run or touch a provider. Revoking only blocks new launches
and the final unsent launch guard; existing runs, history and remote-uncertain monitoring are
preserved. A grant only validates an already-cached Kaggle account; it never discovers accounts,
reads credentials or calls upstream.

## CLI

- `kaggle-token accounts workspace` — scoped read for the selected workspace
  (`--workspace` or `workspace use`), through the same workspace API.
- `kaggle-token accounts grant|revoke <account_ref>` — scoped administration through the API; no
  direct database access.
- `kaggle-token accounts list|refresh|refresh-status` — unchanged explicit operator-only global
  administration. Offline `workspace add-owner` is unchanged.

No global PATH install, daemon or service is added.

## Boundaries respected in this slice

No change to catalog schema, workspace schema, backup, export, grant storage, MCP tools (still
seven). That statement scopes to the implementation and its validation only: the later publication
step did append a CP2 acceptance section to `IMPLEMENTATION_PLAN.md` and a CP2 block to the tracking
issue, as recorded in the CP2 section dated 2026-10-03. Catalog is consumed only through the existing injected read callables
`role` and `account_snapshots`. No **actual live** credentials, provider calls, launches,
cancellation, reconciliation, budget reset or Serve/ACL/Funnel change were performed while
validating this slice. This is a validation boundary, not a product limit: in production the
launch route is exactly what a coordinator or a granted workspace member uses to spend the
configured account budget on real Kaggle runs, with resume keeping the pinned account.

## Evidence

Temporary schema-4 catalog plus real temporary workspace SQLite files, `TestClient`-level API
tests with monkeypatched inventory, a fail-hard provider-policy guard and stopped dispatch, and a
real CLI process against a disposable API process in local mode (identity derived by the API from
the loopback request, no forged identity header, session cookie or CSRF token). Role matrix
(owner/member/viewer, coordinator as member and as viewer, workspace owner who is not the
coordinator, no grants versus not-ready grants) is asserted against the real API guards, together
with the bounded-read counts and the canonical/legacy/malformed quota shapes. See
`agent_platform/tests/test_workspace_account_access.py`. A live Kaggle resume is **not** claimed:
resume keeps its pinned-account read guard and is covered without live proof.

## Connection-state follow-up (CP2, 2026-10-03)

An App-only follow-up after the CP2 acceptance above: a successful identity plus workspace-list read
now reports a healthy connection with zero workspaces, the global Refresh has immediate pending
feedback and its own single flight, and the workspace selection is read after the awaits. Scoped
account access, grant storage, catalog schema and the resource panels are unchanged. Evidence, exact
commands and limits are recorded in `IMPLEMENTATION_PLAN.md` under "CP2 follow-up - empty-bootstrap /
global-refresh connection state (2026-10-03)": nine browser scenarios, 304 named checks, zero failures,
114.0 s on temporary SQLite/API fixtures, with the full backend suite explicitly not rerun for this
App-only change.
