# Notion team notes in the run inspector — operator note

The panel shows the **cached** copy already imported for the selected run. It never reads Notion or
writes, and claims no live page read. Producer, queue and lane: `NOTION_HUMAN_NOTES.md`.

## Inspecting the cached notes

1. Click the run row and find **Notion team notes**; it is **collapsed by default**, its summary
   naming the import state and the last attempt.
2. Expand it for the accepted revision, author line, last attempt, and any local change since;
   accepted text stays as imported, never rewritten.
3. **Observed revision history** lists what was read, oldest first, 20 per page; **Load next revisions
   (20 later ones)** pages it and stops at 100 rows with a note. Nothing is reordered, merged or
   rewritten.
4. Truth kept deliberately: an unknown author reads **Unknown — never inferred**, a missing attempt is
   not recorded, and accepted text is never replaced by a guess.

## Refreshing (workspace owner with coordinator capability)

Queueing spends the shared credential, so the control needs **both** the workspace role owner **and**
the configured coordinator integration capability.

- **Refresh from Notion** queues one bounded, coalescing import and returns immediately; the
  coordinator lane performs it. **Refresh queued** in the summary is the job *status*, not an action.
- Disabled while queueing and during the bounded polling window below; once it ends the button works
  again, so a new refresh can be coalesced while the earlier job is pending.
- Cached reads then run every 3 s, at most 60 s; the panel stops itself, saying the import is
  **neither cancelled nor failed** and keeps its state under the lane.
- **Check status** is offered while polling and after the budget: one manual cached read, no
  additional import queued.

## Who sees the control

Without both requirements it is not offered at all — no disabled button — and a truthful note says
why: an owner without the capability reads that queueing spends the shared credential only the
coordinator owner may use. A disabled **Refresh from Notion** is different: the binding is off, and
the note points at the run mirror.
