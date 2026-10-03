# Tailscale identity access (shared mode)

Offline slice. **Serve is currently disabled on this PC and no live identity, two-device or
CLI verification has been run.** Everything below is the contract the code enforces; the
manual gates in §7 are still OPEN.

## 1. What this mode is

`AGENT_AUTH_MODE=tailscale` lets a small allowlisted team reach the coordinator over a private
Tailscale Serve HTTPS origin, replacing the transitional GitHub OAuth path for identity.

- The app still binds **loopback only** and uvicorn runs with `proxy_headers=False`.
- The actor is `tailscale:<login>`, derived by the server from exactly one verified
  `Tailscale-User-Login` header. Actor identity is never read from the request body or query.
- **There is no local-owner fallback.** A missing, unknown, tagged, Funnel, duplicate or
  malformed identity is rejected; it never resolves to `local-user`.
- No password store, OAuth service, session table, cookie, CSRF secret or sidecar is added in
  this mode. `github` and `local` behaviour is unchanged.

## 2. Settings

```ini
AGENT_AUTH_MODE=tailscale
AGENT_PUBLIC_URL=https://<coordinator>.<tailnet>.ts.net
AGENT_TAILSCALE_ALLOWED_LOGINS=<owner-login>,<member-login>,<member-login>
AGENT_TAILSCALE_OWNER_LOGIN=<owner-login>
```

`AGENT_PUBLIC_URL` is validated **raw, before any trimming**, because `urlsplit` silently deletes
CR, LF and TAB and because stripping first would turn `https://host////` into a bare origin. It
must be a lowercase HTTPS **DNS** origin: no path, query, fragment, userinfo, wildcard, IP literal
(IPv4 or bracketed IPv6), trailing dot, port `0`, port above `65535`, or non-canonical port
spelling (`:0443`, `:+443`, `:`). Exactly one trailing `/` is tolerated on input and normalised
away; two or more are a path and are refused.

The stored origin uses the spelling a browser serialises in `Origin`: the default HTTPS port is
**omitted**, so `https://<coordinator>.<tailnet>.ts.net:443` is accepted on input and stored as
`https://<coordinator>.<tailnet>.ts.net`, while a non-default port (for example `:8443`) is kept
exactly as written. That is what keeps the CORS allow-list, the write-`Origin` check and the
browser's own default-port serialisation in agreement. A directly constructed `Settings` must
already be in that canonical form — a non-canonical value fails fast instead of being silently
reinterpreted. Startup fails fast on every rejection; no non-tailscale mode changes its historical
trailing-slash trimming.

`AGENT_TAILSCALE_OWNER_LOGIN` alone is valid while `auth_mode=local` — that is what the offline
association in §7 checks against, before shared mode or HTTPS exists. When an allowlist is
configured, the owner login is required and must be a canonical lowercase member of it.

Denial behaviour: absent identity → **401**; non-allowlisted login → **403**; Funnel → **403**;
duplicate/malformed/overlong identity, duplicate `Host`, duplicate `Origin` and any unexpected
or malformed `Host` authority → **400**; foreign, `null` or dev-server `Origin` on a write →
**403**; non-loopback socket peer → **403**.

Browser writes must carry the configured origin when they send one. A request with no `Origin`
is treated as a non-browser CLI/MCP client and is admitted through the same verified identity
branch, so `sdk/client.py` and the CLI work unchanged.

## 3. Identity headers and the installed source

Header injection is implemented by the Tailscale daemon, not by this app. Verified against the
Go source at the installed release:

- [v1.98.10 `ipn/ipnlocal/serve.go`](https://raw.githubusercontent.com/tailscale/tailscale/v1.98.10/ipn/ipnlocal/serve.go)
  (installed client `tailscale --version` → `1.98.10`, commit `0ee734d3…`).
- [`main` `ipn/ipnlocal/serve.go`](https://raw.githubusercontent.com/tailscale/tailscale/main/ipn/ipnlocal/serve.go) agrees on every cited line.

`addTailscaleIdentityHeaders` deletes `Tailscale-User-Login`, `Tailscale-User-Name`,
`Tailscale-User-Profile-Pic`, `Tailscale-Funnel-Request` and `Tailscale-Headers-Info` first
("Clear any incoming values squatting in the headers"), then sets them from `WhoIs`. Every
early return — no serve context, Funnel, `WhoIs` failure, or `node.IsTagged()` — leaves them
deleted, so **absent headers are the fail-closed signal**. Tagged devices are never given a
user identity. Non-ASCII values are RFC 2047 Q-encoded; the app maps plain and encoded forms
onto the same login, and rejects encoded CR/LF/control bytes as well as raw ones.

`Tailscale-Headers-Info` is informational only and is never treated as authentication.

**The `Host` header is client-controlled.** `reverseProxy.ServeHTTP` calls `r.SetURL(rp.url)`
(which clears `Out.Host`) and then explicitly restores `r.Out.Host = r.In.Host`. Routing is
chosen by TLS SNI, not by `Host`. The API therefore parses `Host` strictly and compares it to
the configured origin's hostname and effective port: hostname case-insensitively, port as an
explicit decimal `1..65535`, or implicit `443` when the port is absent. An empty, non-numeric,
leading-zero (`:0443`), signed, multi-colon or overlong port never degrades to `443`.
`X-Forwarded-*` are never treated as authentication, and `proxy_headers=False` keeps uvicorn
from rewriting anything from them.

## 4. Trusted-localhost limitation (read this before enabling Serve)

**Identity headers are not signed and not cryptographically authenticated.** They are asserted
by the local Tailscale daemon. Any process running as the coordinator's OS user can connect to
`127.0.0.1:8780` and forge `Tailscale-User-Login`. Serve's spoof-stripping only applies to
requests that actually traverse Serve.

The security of this mode therefore rests on an explicit assumption:

> The backend's loopback port is reachable only by trusted local code (the Tailscale daemon and
> this application).

That assumption is backed by **G5** in §8, not by the header itself. This is why there is no
loopback-owner convenience flag: such a flag would add no real security but would hide the
assumption. Same-host access through Serve is intentionally left to real two-device acceptance
rather than being solved with a privilege fallback.

## 5. Roles: configured coordinator owner vs workspace role

Two different things, deliberately not merged:

- **Workspace role** (`owner` / `member` / `viewer`) lives in `workspace_members` and is checked
  by `catalog.authorize`. Creating a workspace makes you its owner — in shared mode only the
  coordinator owner creates spaces, as below. That is *not* coordinator ownership.
- **Configured coordinator owner** is the single `AGENT_TAILSCALE_OWNER_LOGIN`. It never follows
  workspace membership or the allowlist.

**Spaces are coordinator-managed.** In shared mode only the configured coordinator owner may create
a workspace (`POST /v1/workspaces`) or re-run workspace provisioning
(`POST /v1/workspaces/{id}/provision`). Provisioning additionally requires an existing owner
membership on that workspace, and a non-member receives the same generic not-found answer as an
unknown identifier, so no other workspace's details are disclosed. Workspace ownership never
confers machine ownership, and there is deliberately **no owner promotion or transfer path**. This
guard exists because the restriction below is fail-closed: a member-created space would be stranded
with no actor able to configure it. Pre-existing member-owned spaces keep their existing roles;
members work inside the spaces the coordinator grants them.

**Temporary safe shared-mode restriction.** Per-workspace resource grants are **storage-only** so
far: catalog schema 4 adds an additive `workspace_account_grants` table behind a narrow port (no
role, permission or actor-scope parameter) with released-v3 backup compatibility, but **no route,
service, CLI, GUI or job path reads or writes that table yet** — there is no grant API and no
enforcement. Until the CP2 slice wires that storage into authorization, every path that spends a
globally configured private resource is limited to the configured coordinator owner — *in addition
to* any existing workspace-owner check:

| Coordinator-owner-only in shared mode | Why |
|---|---|
| global Kaggle account inventory, discovery, refresh, refresh status | private account identities |
| **local** provider run launch and any run resume | spends the owner's local machine and re-reads managed inputs |
| Kaggle run launch | coordinator owner, or a member the workspace has granted that **exact** account; the launch policy stays owner-configured |
| proposal approval that launches a run | same, and reads pinned managed inputs |
| requests/commands selecting the authorized local agent CLI | local code execution as the owner |
| workspace config write, experiment creation / executable-code selection | selects the workload, recipe and pinned input the owner will later approve |
| Notion configure / initialize / sync, W&B tracking bind / refresh | reuse globally configured private credentials |

These guards reject **before** any launch-policy lookup, upstream call, run row, job row or
launch intent is created. A member who owns a pre-existing workspace is still not the coordinator
owner, so that workspace's role never bypasses the restriction, and a workspace grant only ever
authorizes the single account reference recorded for that workspace.

Members keep the ordinary collaboration surface inside spaces granted to them: idea requests,
comments, notes, viewing granted workspaces, and cancelling their **own** runs (launcher-or-owner,
already enforced). Viewers stay read-only.

> **Grant storage is now enforced.** Catalog schema 4 grant rows are read by the CP2 access
> checker: `GET /v1/workspaces/{id}/accounts` reports the granted accounts with server-derived
> capabilities, the coordinator owner grants and revokes exact accounts per workspace, and the
> launch route authorizes provider plus exact account through that checker before any provider
> policy, catalog snapshot or source-input lookup. A member of a workspace that holds a ready
> grant can therefore launch a reviewed Kaggle run on that account; local execution, workload
> configuration and shared-integration credentials remain coordinator-owner-only.

## 6. Managed input paths (correcting an earlier claim)

An earlier draft of this document claimed a member could direct the coordinator to read an
**arbitrary local file**. **That was wrong and is retracted.** The real validation, verified in
source, is already in place:

- `LocalResearchProposalInputs.__init__` (`agent_platform/infrastructure/persistence/research_proposal_inputs.py:15`)
  pins and resolves the managed `research` and `data` roots.
- `_read_bounded` (`:49`) walks the path rejecting symlinks, junctions and reparse points at
  every level, rejects anything that escaped its configured root, and bounds size to `100 MB`.
- `read_dataset` (`:78`) rejects absolute paths, `..`, empty parts and backslashes before
  joining onto the managed data root.
- Run launch additionally resolves `data.path` and rejects anything outside
  `project/agent_platform/data` (`agent_platform/apps/api/main.py:410`).
- Proposal approval is coordinator-owner-only and re-verifies the dataset SHA-256 against the
  approved pin before reading (`agent_platform/application/research_service.py:112`).
- A member's `data_spec` is **validated and persisted, never read from disk** at submission
  time; the disk reads happen only in the owner-gated approval path above.

The genuine residual issue was narrower than "unlimited read": the workspace **config** was
member-writable, so a member could choose *which already-managed* data file the owner later
approves — input poisoning, not filesystem escape. That is closed for this slice by making the
config write coordinator-owner-only (§5). No managed-path validation was reimplemented.

Backup is an offline owner command (`python -m agent_platform.apps.backup`), never an HTTP
route. Workspace `provision` remains workspace-owner recovery of that workspace's own database.

## 7. Manual steps (only after this slice is reviewed)

Enable in this order. Do **not** enable Serve while `auth_mode=local`.

1. **Configure the coordinator owner login while still in local mode**, so the offline
   association has something to check against:
   ```ini
   AGENT_AUTH_MODE=local
   AGENT_TAILSCALE_ALLOWED_LOGINS=<owner-login>,<member-login>
   AGENT_TAILSCALE_OWNER_LOGIN=<owner-login>
   ```
   No HTTPS origin is required at this step.
2. **Create the team's spaces, then associate the owner identity** — still local, before shared
   mode exists. `auth_mode=local` still permits workspace creation, so the coordinator creates
   each space here (add further spaces later as the coordinator owner through Serve):
   ```
   python -m agent_platform.apps.cli --project . --workspace <workspace-id> \
       workspace add-owner --login <owner-login> --confirm
   ```
   Offline, additive, idempotent. It requires the configured local owner to already own that
   workspace, refuses an existing non-owner membership, and never rewrites `created_by`,
   historical launchers or account references. It never associates every workspace at once.
3. **Switch to shared mode**: set `AGENT_AUTH_MODE=tailscale` and add the canonical
   `AGENT_PUBLIC_URL=https://<coordinator>.<tailnet>.ts.net`, then restart the authorized
   backend only, still on loopback:
   ```
   python -m agent_platform.apps.cli --project . serve --host 127.0.0.1 --port 8780
   ```
   `serve --host` refuses any non-loopback bind. Assert shared mode is live *before* exposing it:
   ```
   curl.exe -s http://127.0.0.1:8780/health
   ```
   `auth_mode` must read `tailscale`. Spaces are coordinator-managed from here on: only the
   configured coordinator owner can create a workspace or re-run provisioning, so use the owner
   identity over this HTTPS origin (or create the spaces before switching modes, per step 2).
   Members work inside the spaces the coordinator grants them and cannot create their own.
4. **Human, owner-only:** enable private HTTPS Serve:
   ```
   tailscale serve --bg --https=443 http://127.0.0.1:8780
   ```
   Tailnet-only; never Funnel.
5. **Second user-owned device** (tagged devices are refused by design): confirm `/v1/me` shows
   `tailscale:<login>`, workspace scoping matches the grants, member/viewer roles behave as in
   §5, and CLI access works over the HTTPS origin with no GitHub login.

## 8. G5 — owner-only OS isolation

Before any member-supplied code runs locally, the owner must restrict the Windows
identity/filesystem so that members cannot place code in, or reach, the coordinator's user
context or its loopback API port. `venv`/subprocess isolation is **not** an OS sandbox. Keep the
backend port local, keep Serve tailnet-only, and do not run untrusted member code as the
coordinator's OS user.

## 9. Status

- Serve: **OFF**. No ACL, invite, SSH or Funnel change was made.
- Live identity, two-device and CLI parity: **unverified**.
- Spaces are **coordinator-managed** in shared mode: only the configured coordinator owner creates
  a workspace or re-runs provisioning, and there is no owner promotion or transfer path. Members
  work inside the spaces granted to them.
- Workspace account/connector grants: **storage only**. Catalog schema 4 holds an additive
  `workspace_account_grants` table with released-v3 backup compatibility, but no grant API, no
  enforcement and no GUI wiring exist yet, so the temporary coordinator-owner restriction on every
  path that spends a private resource still applies.
- GitHub transitional login is retained until Tailscale parity is verified on real devices.
- Overall gates remain **OPEN**.

## CP2 status note (2026-10-03)

Workspace account grants are now stored (catalog schema 4) and read per workspace; the member-facing
panel reflects the caller's role-derived capabilities for that workspace only, and an error from one
workspace cannot disable another workspace's capabilities or show that workspace's grant notice.

Honest limits for this document: the shared mode was NOT validated with a real Tailscale Serve run or
two devices - identity is exercised through the injected `tailscale-user-login` header in
fixture-based tests. No historical state migration is claimed. Acceptance evidence for the slice is
appended to `IMPLEMENTATION_PLAN.md` in the CP2 section dated 2026-10-03.
