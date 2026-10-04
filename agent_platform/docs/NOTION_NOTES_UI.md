# Notion team notes in the run inspector — operator note

Reading is local and passive: the panel shows the **cached** copy this workspace already imported
for the selected run. It never reads Notion itself, never writes anything, and nothing here claims a
live Notion page was read or accepted. Producer, queue and lane: `NOTION_HUMAN_NOTES.md`.

## Inspecting the cached notes

1. Open the workspace, click the run row, and find **Notion team notes** in the run inspector. It is
   **collapsed by default**; the summary line already names the import state and last attempt.
2. Expand it to see the accepted revision, its author line, the last attempt observed, and whether
   local run notes changed since the import. The accepted text is shown as it was imported.
3. **Observed revision history** lists the revisions that were read, oldest first, 20 per page.
   **Load next revisions (20 later ones)** pages through them; the panel stops at 100 rows and says
   so rather than offering more. Nothing is reordered, merged or rewritten.
4. Truth kept deliberately: an unknown author reads **Unknown — never inferred**, a missing attempt
   is not recorded, and accepted text is never replaced by a guess when a later read fails.

## Refreshing (owner or coordinator)

- **Refresh queued** queues exactly one durable import job for this run and returns immediately; the
  coordinator lane performs it. The control is disabled while a job is pending, so a double click
  cannot queue a second one.
- The panel then reads the cached record every 3 s, for at most 60 s. At the end of that budget it
  stops on its own and states that the queued import is **neither cancelled nor failed** — the job
  keeps its own state under the lane.
- **Check status** performs one manual cached read at any time, including after that budget. It
  never queues another job and never contacts the provider.

## Limits

Cached-only by design: no auto-sync loop, no comment merging, no provider call from the panel, no
live Notion acceptance claim. A capability the signed-in actor lacks keeps the refresh control
disabled with its truthful reason instead of failing at the click.
