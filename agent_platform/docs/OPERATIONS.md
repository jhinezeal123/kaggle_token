# Operations runbook — one local coordinator

One page for running the coordinator on a single machine: setup, start/stop, status, permissions and
policies, troubleshooting, and backup/restore. It indexes the deeper notes instead of repeating them.
Commands below are the shipped ones; run them from the project root (the directory containing
`agent_platform/`) or pass `--project <root>` to the CLI.

## 1. Setup and local activation

* Python 3.12 with `requirements-platform.txt`; no database service, no container.
* Local single-user mode is the default (`AGENT_AUTH_MODE=local`, `AGENT_LOCAL_USER=local-user`) and
  accepts loopback clients only (`agent_platform/apps/api/auth.py:157`).
* Point the coordinator at its data directory: `AGENT_CATALOG_PATH=<data-dir>/catalog.sqlite3`
  (default `.runtime/platform/catalog.sqlite3` under the current directory).
* Owner credential root: `AGENT_KAGGLE_ACCOUNT_ROOT=<dir>` (`accounts.json` plus credential files;
  default is the project root).
* Every integration is off until configured: `AGENT_NOTION_TOKEN`, `AGENT_CODEX_CLI_ENABLED`,
  `AGENT_CLI_ENABLED`, `AGENT_WANDB_READER_ENABLED` (`agent_platform/apps/settings.py:238`).
* Design detail: [ARCHITECTURE_PROPOSAL.md](ARCHITECTURE_PROPOSAL.md),
  [RUNTIME_AND_INTEGRATIONS.md](RUNTIME_AND_INTEGRATIONS.md), [UI_SPEC.md](UI_SPEC.md).

## 2. Start and stop

```powershell
python -m agent_platform.apps.api                      # http://127.0.0.1:8780
python -m agent_platform.apps.cli serve --port 8791    # explicit host/port
```

Stop the process (Ctrl+C or end it). The coordinator lock is a process-lifetime OS lock, so nothing
has to be deleted after a stop or a crash. Startup runs recovery once
(`agent_platform/apps/bootstrap.py:426`).

## 3. Is it running, and what is failing

* `GET /health` → `coordinator_lock: held`, `scheduler_running: true`, `auth_mode`.
* `GET /v1/workspaces/<workspace_id>/health` → cached account freshness (stale/quota/session counts)
  and scheduler health; bounded, no provider call.
* CLI: `status`, `runs list --watch --interval 3`, `run show <run_id>`,
  `run logs <run_id> --after <n>`, `run follow <run_id>`, `accounts refresh-status <job_id>`.
* Per-run history is durable: `run logs` is the record of what the coordinator observed and did.

## 4. Accounts, permissions and policies

* Inventory and refresh: `accounts list`, `accounts refresh <account_ref>`,
  `accounts refresh-status <job_id>`.
* Workspace grants: `accounts workspace`, `accounts grant <account_ref>`,
  `accounts revoke <account_ref>`; owner association: `workspace add-owner --login <login> --confirm`.
* Kaggle launch gate: `kaggle gate-status`, `kaggle verify <account_ref>`,
  `kaggle gate-configure <account_ref> --max-runs N --max-runtime-seconds N --target-python X
  --enable --authorize-launch` (both switches are separate owner approvals).
  The gate keeps its policy, its one-use reservations and its observed identity in the data
  directory: `kaggle-smoke-policy.json`, `kaggle-smoke-reservations/`,
  `kaggle-verified-identity.json` (`agent_platform/infrastructure/kaggle_gate.py:26`).
* Re-enabling or re-sizing the gate with the same verified account, username and pinned target
  Python keeps the runtime diagnostic that proved that target, so raising `--max-runs` makes the
  remaining allowance usable again and re-running with the same cap still reports the allowance as
  spent. The measured probe is never re-used across a different account, username target or runtime
  profile: that drops the pin and leaves the gate not ready, and no caller can supply a probe
  reference. Reservations are never released or renumbered by `gate-configure`.
* Shared/team mode: [TAILSCALE_ACCESS.md](TAILSCALE_ACCESS.md),
  [TEAM_LOGIN_SETUP.md](TEAM_LOGIN_SETUP.md),
  [WORKSPACE_ACCOUNT_ACCESS.md](WORKSPACE_ACCOUNT_ACCESS.md).

## 5. Troubleshooting

* `DATABASE_UNAVAILABLE` / “Local database is busy”: another process holds the data directory. Look
  for a second coordinator, then retry; the wait is bounded by `AGENT_SQLITE_BUSY_TIMEOUT_MS`.
* Ambiguous launch: the run log records the exact ambiguity (for example
  `save_response_unverified`) and the platform never replays it on its own. Reconcile that exact
  attempt instead of resubmitting it.
* Restart with work in flight: startup keeps the durable handle and observes it; a local submission
  whose process identity cannot be verified becomes `SUBMISSION_UNCERTAIN` and is never turned into a
  new submit (`agent_platform/apps/bootstrap.py:574`).
* Ambiguous Notion log batch: `notion logs-confirm-absent <run_id> --reason "<short reason>"`.
* Integration-specific behaviour: [NOTION_LOG_QUEUE.md](NOTION_LOG_QUEUE.md),
  [NOTION_DELTA_LOGS.md](NOTION_DELTA_LOGS.md), [NOTION_HUMAN_NOTES.md](NOTION_HUMAN_NOTES.md),
  [MEASURED_REQUEST_REPORTS.md](MEASURED_REQUEST_REPORTS.md), [BYO_AGENT_CLI.md](BYO_AGENT_CLI.md),
  [TRAINING_PROPOSAL_EXECUTION.md](TRAINING_PROPOSAL_EXECUTION.md).

## 6. Backup and restore — and what a backup does not contain

```powershell
python -m agent_platform.apps.backup backup  --data-dir <data-dir> --destination <new-dir>
python -m agent_platform.apps.backup restore --backup <new-dir> --destination <another-new-dir>
```

* `backup` needs an idle directory (no pending/running jobs, active runs, active requests, active
  refreshes) and refuses otherwise; the destination must not exist. It snapshots the catalog (auth
  rows scrubbed), every workspace database, the run artifact files, request-owned research
  source/diffs, and the exact non-secret local Kaggle operational state: the smoke policy, the
  observed identity, the runtime profile, every one-use reservation, and the current
  `kaggle-packages/<attempt_id>/` submission journals. It never starts the application.
* Only those exact paths are archived. An unknown, escaping or credential-shaped entry in those
  directories fails the backup instead of being copied, and the **owner account root stays outside
  every backup** — after a restore the account is usable again only when that root is present or
  `kaggle verify` is run, because credentials are never archived.
* `restore` verifies the manifest, hashes, schemas, integrity, foreign keys and journal integrity,
  then installs into a new path. Two changes to the staged copy are reported in the result under
  `kaggle_state` (they are deliberate, not byte-identical): the **launch policy is always restored
  disabled** — `enabled` and `launch_authorized` are cleared while `max_runs` and the other limits are
  retained — and the two local path fields of each journal and stored provider handle are rebound to
  the restored root and resealed. Remote identity fields, versions, sessions and hashes are untouched.
* Because the reservations travel with the archive, a restored directory keeps the **same spent
  allowance**: re-enabling the policy cannot make an already spent one-use run available again.
* Verified end to end on 2026-10-04 against a genuine smoke data directory (one workspace, one
  succeeded Kaggle run, 20 artifact files): both databases reported `integrity_check = ok` with no
  foreign-key violations, the catalog and every artifact file reproduced their manifest hash
  byte-for-byte, the restored coordinator started with the lock held, the scheduler running and the
  run, its 21 artifact rows and its Notion mirror readable through the API, and the restored policy
  was disabled with the single spent reservation preserved.
* Details and exact limits: [LOCAL_BACKUP_RESTORE.md](LOCAL_BACKUP_RESTORE.md).

## 7. Not available yet

* Member-local CLI connector: the member-local connector is the selected design and its APIs are
  being implemented. No commands are documented here until that CLI ships.
* Optional SSH/Colab/Vast or paid-GPU hosts and a second physical device are out of scope for the
  current baseline.
