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
hashes, and managed paths before atomically installing the files. It does not overwrite an existing
destination or start the application. Local run-bundle references are rebased only when their copied
artifact manifest matches the run's stored hash; remote references and other run metadata are
preserved. Review run and account state before starting the application against the restored catalog.
Normal startup recovery applies after that explicit start; a restored backup is not permission to
retry an uncertain external submission.
