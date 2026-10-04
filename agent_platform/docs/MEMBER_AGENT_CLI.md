# Member-local agent CLI connector (foreground)

A member runs this workspace's member-local research stages on **their own machine**, in one
foreground command, with **their own** authorized agent CLI. The coordinator never runs a
member-local stage itself and never sends an executable, model or argv: the member's project
configuration is the only source of the local agent profile.

```bash
python -m agent_platform.apps.cli --project <this checkout> --api <coordinator URL> \
  --workspace <workspace id> member work --profile <the profile this project is configured with>
```

One command, one workspace, foreground. `--project`, `--api`, `--workspace` and `--profile` come
from the command line or from the selected project's `.runtime/ailab.json`; anything missing or
wrong is refused locally, before any HTTP request, agent CLI, database or background worker starts.
`member work --help` prints help only: it opens no socket and starts nothing.

## Coordinator setup (one flag, default off)

- `MEMBER_CLI_ENABLED=true` — compose the member-local profile and its claim route. With the flag
  unset (or false) nothing changes: no route, no profile, no requests admitted for it.
- `GET /v1/me` reports `member_cli_enabled` so a client can tell the difference before submitting.

A member-local request is admitted **only while that member's connector is polling**: without a
connector the request parks in `WAITING_USER` with `missing_items: ["member_worker_connected"]` and a
resubmit action, and **no stage job exists** — no earlier stage will run later, and the request must
be submitted again once the connector is up.

## Member machine setup

The member's own project configures the agent CLI exactly as the coordinator's BYO profile does
(see `BYO_AGENT_CLI.md`), because it is the same adapter, resolved locally:
`AGENT_CLI_ENABLED=true`, `AGENT_CLI_PROFILE`, `AGENT_CLI_EXECUTABLE` (absolute native executable),
`AGENT_CLI_ARGS` (JSON argv vector, never a shell), optional `AGENT_CLI_ENV_PASSTHROUGH`, and the
owner caps. `AGENT_CODEX_CLI_ENABLED` selects the existing Codex profile instead; the two are
mutually exclusive. A profile the project is not configured with is refused before anything runs.

Authentication uses the existing surfaces only — no pairing, token or new login workflow:

- a signed-in browser session for the coordinator: pass its cookie session and CSRF token through
  the existing `AGENT_PLATFORM_SESSION` / `AGENT_PLATFORM_CSRF` environment inputs, and the client
  sends the matching `Origin` on mutating calls;
- or the coordinator's local trusted-proxy mode over loopback (`AGENT_AUTH_MODE=local`).
  Tailscale identity headers are added by the trusted proxy in front of the coordinator; the
  connector never forges a login header. Do not put a secret on the command line.

## What one run does

1. Validates project, workspace, coordinator URL and the local profile once, then reports
   `connected`, `idle`/`waiting` while it polls for a claim every ~5s (no busy loop).
2. Claims one stage, verifies the frozen context (`request_id`, `role`, `timeout_seconds`,
   `max_output_bytes`, prompt) against its digest, and prepares one isolated job directory inside
   the project: `.runtime/member/<job id>/`. An unverifiable or already expired claim is answered
   with an honest failure receipt and no agent call.
3. Runs the configured agent CLI **once** for that lease, as a real child process, with the
   project as its only allowed root, while a small heartbeat thread every ~3s renews the lease and
   watches the coordinator's cancel state and metadata.
4. Reports one of the documented receipts (`done`, `failed`, `cancelled`) with the lease nonce and
   the frozen context digest. Failure codes are fixed and the message is empty:
   `agent_not_authenticated`, `cli_exit`, `cli_timeout`, `invalid_output`, `worker_error` — each
   with its own fixed hint in the coordinator's view. Raw agent stdout/stderr stays in the local
   job log (`worker.log` next to the prepared request), never in a row, event or HTTP body.

## Stops, cancellations and reconnects

- **Ctrl+C** stops the active local agent process and **proves it dead** before anything is
  acknowledged, then exits. A stop that cannot be proven dead sends no cancellation
  acknowledgement and no result, exits with code 1, and the connector must be restarted by hand.
- **Coordinator cancellation, revoked lease, stale lease or an unreachable coordinator** stop the
  local process the same way and fail closed: the connector does not report a result it cannot
  stand behind.
- An **unknown send outcome** (timeout, connection reset, mid-flight 5xx) retries the *identical*
  frozen receipt a bounded number of times. It never re-runs the agent CLI for that lease, and a
  refused receipt (401/403/409) is never retried.
- Leaving the connector (idle or interrupted) leaves no background worker, agent process or
  service behind. Job results are never resumed or re-executed automatically: after a restart,
  old jobs are not claimable again — the coordinator parks the request for a fresh submission.

## What is not in this release

- No daemon, service, autostart, global PATH entry, system-wide install or global configuration:
  one foreground command per member machine, one project at a time.
- Any task kind can be proposed through this connector. Execution through the owner approval path
  is the existing pinned **Processing** route (ETC notebook, preflight, pinned CSV, expected
  outputs, no official score). EDA/Testing/Other owner-supplied modules are proposal-only until an
  owner contract for them exists.
- **Budget gates that are still open:** no physical second-machine run has been performed, and no
  *native* (non-fixture, real model/vendor) agent CLI invocation is included in this release's
  evidence — those runs are pending explicit budget approval. Protocol evidence uses a clearly
  labelled fixture executable that speaks the same request/response contract.
- An owner approving **another member's** frozen proposal is not possible yet: the approval route
  requires the workspace/machine owner while the proposal validator requires
  `request.created_by == approving actor`, so today's executable path is single-actor
  (author approves own proposal). Preserving the author pin while letting an authorized owner
  approve is the next integration packet.
