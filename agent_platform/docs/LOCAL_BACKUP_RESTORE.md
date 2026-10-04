# Local coordinator backup and restore

The offline command snapshots one idle coordinator data directory. It does not start or stop the
application, cancel jobs, launch runs, refresh accounts, or contact a provider.

```powershell
python -m agent_platform.apps.backup backup `
  --data-dir "D:\Documents\kaggle_token\agent_platform-data" `
  --destination "D:\Backups\agent-platform-2026-10-02"
```

The destination itself must not exist; its parent directory must already exist. Backups include the
catalog, each registered workspace database, run artifact files, and request-owned research source
and diff files. Session and OAuth-flow rows are removed from the copied catalog before it is vacuumed;
the live catalog is unchanged. Account snapshots retain only their existing safe metadata fields.
Tokens, cookies, `.env` files, caches, and unrelated files are not copied.

Backups also carry the exact non-secret local Kaggle operational state, because it is the durable
proof of an exact remote attempt: `kaggle-smoke-policy.json`, `kaggle-verified-identity.json`,
`kaggle-runtime-profile.json`, every `kaggle-smoke-reservations/<sha256>.json.<run_id>.json`
reservation, and the current `kaggle-packages/<attempt_id>/` submission journals (`intent.json`,
`receipt.json`, `kernel.ipynb`). Reservation files travel with their exact names, bytes and hashes, so
a restored directory keeps the same spent allowance. Only those exact paths are archived: an unknown,
escaping or credential-shaped entry in those directories fails the backup instead of being copied, and
the owner account root (the registry and the credential files) is never part of a backup. Other
data-directory content is out of scope.

Backups refuse to run while another coordinator owns the data directory lock or while catalog refresh,
workspace jobs, active runs, or research requests are pending or running. The error lists the affected
IDs and states. Stop the coordinator normally and resolve or review active work before retrying; the
backup command never terminates a process or changes work state. Ambiguous external submissions remain
ambiguous and are not retried by backup or restore.

Restore into a new, empty path (the path itself must not exist):

```powershell
python -m agent_platform.apps.backup restore `
  --backup "D:\Backups\agent-platform-2026-10-02" `
  --destination "D:\Restored\agent-platform-data"
```

Restore verifies the manifest, file hashes, SQLite schemas, integrity and foreign keys, research diff
hashes, Kaggle reservation and journal integrity, and managed paths before atomically installing the
files. It does not overwrite an existing destination or start the application.

Two intentional changes are made to the staged copy, and the restore result reports them under
`kaggle_state` instead of claiming byte identity for those files:

* **The launch policy is always restored disabled.** Only `enabled` and `launch_authorized` are
  cleared; `max_runs`, `max_runtime_seconds`, `max_package_bytes`, `target_python` and every other
  recorded limit are retained. The restored reservations keep the exact spent allowance, so an
  explicit owner re-enable is required before any launch and it cannot recover or duplicate what was
  already spent. An archive without those files stays restorable and is simply not launchable.
* **Local journal paths are rebound, and the journals are resealed.** A package journal stores two
  absolute local paths — `bundle_ref` (the run's artifact directory) and `package_path` (the copied
  `kernel.ipynb`). Restore rewrites only those two fields to the restored root, recomputes the
  journal's own `intent_sha256`, and updates the receipt's `intent_sha256` and `receipt_sha256`. The
  same two fields are rebound inside the run's stored provider handle. Every remote identity field —
  account, ref, slug, version, session, kernel id and the manifest, source and package hashes — is left
  exactly as recorded, and the notebook bytes are never rewritten.

Local run-bundle references are rebased only when their copied artifact manifest matches the run's
stored hash; remote references and other run metadata are preserved. Review run and account state
before starting the application against the restored catalog. A restored account is only usable after
the owner account root is present again or identity verification is repeated, because credentials are
never archived. Normal startup recovery applies after that explicit start; a restored backup is not
permission to retry an uncertain external submission.
