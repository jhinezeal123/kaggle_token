# Local workspace report export

Export a read-only Markdown snapshot of one workspace without starting the coordinator, scheduler, provider adapters, or agent runtime. The exporter reads the catalog and selected workspace database in separate SQLite read transactions. It records the export time and does not claim the two files form one atomic cross-database snapshot.

Create the destination parent first, then choose a destination directory that does not already exist and is outside the coordinator data directory:

```powershell
python -m agent_platform.apps.export_report `
  --data-dir .runtime/platform `
  --workspace-id ws_<generated-workspace-id> `
  --destination .runtime/reports/workspace-review
```

The command writes `report.md`. Add `--include-logs` to include the latest 200 log rows per run in collapsed Markdown details. Logs are omitted by default; detected sensitive content in a log, comment, note, request, or event detail is replaced with a redaction marker.

The report includes the selected workspace’s experiment and run metadata, persisted metrics/observations, safe data and evaluation pins, research request status and stages, comments, event metadata, and artifact hash evidence. It preserves nonterminal and ambiguous run states as stored. ETC measurements are shown as recorded observations; the report does not create a training score. Event payloads, run execution handles, account snapshots, sessions, OAuth verifiers, credential names, private endpoint data, and arbitrary stored JSON are not exported.

Artifact records link to local coordinator files only when the relative path is contained, has no symlink/reparse component, is a regular file, and its recorded SHA-256 (and size where applicable) matches. Request proposals link only to the request-owned `proposed.diff` after the stored report hash matches. Missing, unsafe, or mismatched evidence is labeled unverified and receives no link. The command writes only the Markdown file; referenced evidence is not copied, so these links work only where the coordinator files are available. The output is not a portable evidence bundle or a GitHub publication.

The destination must be new, its parent must already exist, and it must be outside the source data directory. The exporter does not take or release the coordinator lock and does not change SQLite rows, run states, jobs, requests, providers, or credentials. A read-only report can reflect different moments across the catalog and workspace files if the coordinator is changing them during export.
