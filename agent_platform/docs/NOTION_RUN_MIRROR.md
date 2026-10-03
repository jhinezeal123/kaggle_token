# Notion run mirror — operator note

Optional, owner-controlled mirroring of persisted run snapshots into Notion. It is **off by
default** and the GUI never claims otherwise. Enabling it is a deliberate, owner-only sequence;
the run inspector panel itself only reads cached local state.

## Enabling it

1. Share the intended Notion parent page with the workspace's Notion integration.
2. In the run inspector, open **Notion run mirror** and paste the parent page UUID, then
   **Save parent page**. Saving a parent page resets the binding and revokes any queued job of an
   older binding.
3. **Initialize collection** creates (or finds) the run collection under that page. If a previous
   create was interrupted, the panel asks for an explicit "I inspected…absent" confirmation
   before it will retry.
4. **Sync workspace runs** queues the durable workspace-level sync job. It covers every run in the
   workspace, not only the selected one, and is only enabled once the collection is `READY`. The
   selected run is named only when confirming an uncertain page create (`confirm_absent_run_id`).

The panel reads local SQLite only; the durable sync jobs are what actually contact Notion, and
they run in the platform's own single worker lane.

## What the states mean

| Panel state | Meaning |
| --- | --- |
| `Off · needs setup` | Mirroring is currently off for this workspace, so no new sync will be queued. This reports the last recorded local binding only — a page mirrored while a binding was enabled may still exist in Notion. |
| `No run page yet` | Binding exists but this run has no page recorded in the current binding. |
| `Older binding` | The cached page handle belongs to a superseded binding, so its handle is not shown or linked. Re-sync the current binding to map the run again. |
| `Sync pending` | The run's local version is newer than the acknowledged mirror snapshot. The Notion page is behind the local record. |
| `Syncing` | A durable local sync job is running; the panel shows cached state and does not wait on Notion. |
| `Synced` | Notion acknowledged the run at the shown version. |
| `Page create uncertain` | A page create may or may not have reached Notion. Inspect the collection before confirming absence; nothing is re-sent automatically. |
| `Needs a person` / `Sync error` | The last sync stopped and reports a category plus the required action. |

A failed or in-flight sync is reported as `Sync error`, `Needs a person` or `Syncing`, never as
`Sync pending`. Those snapshots normally also carry a newer local revision, so the version line
stays dirty at the same time — the outcome state is what is shown, and dirtiness is reported
alongside it rather than replacing it.

## Reading the version line

`Local vN · acknowledged vM` compares the run's persisted local version with the version Notion
last acknowledged for that binding. When `N > M` (or nothing has been acknowledged) the panel
adds a **local version newer than Notion** marker. `desired_version` alone is not evidence that
Notion saw anything: only an acknowledgement is.

## Access

Owners get the write controls. Members and viewers see the same cached state with no write CTA and
a note that only owners can change the binding or queue jobs. Page and collection links are only
rendered for validated `https` `notion.so`/`notion.com` URLs, and never for a stale binding.
