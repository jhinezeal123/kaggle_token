# Notion human notes: read-only import of a run's team notes

Status: **import-only**, cached/read-only, manual bounded refresh. Two-way export,
comments, author mapping, automatic polling and any Notion write are **not**
implemented and **not claimed**. No live Notion read or write was performed while
building or verifying this slice.

## What this is

One mapped run page has a team-owned rich-text property (`Notes`). This slice
imports that human text into the workspace as **data**: through a cached
projection and an append-only local revision history, with an explicit,
owner-triggered, bounded refresh. It never overwrites the platform's own
`runs.notes`, never touches `comments`, run status, metrics or intent, and it
never writes to Notion.

| Layer | File |
| --- | --- |
| Ports/contracts | `agent_platform/ports/notion_notes.py` |
| Local semantics | `agent_platform/application/notion_notes.py` |
| Durable store + queue | `agent_platform/infrastructure/persistence/notion_notes.py` |
| Provider read (read-only) | `agent_platform/infrastructure/notion_transport.py` (`get_run_notes`) |
| Schema step v11 | `agent_platform/infrastructure/persistence/schema.py` |
| HTTP routes | `agent_platform/apps/api/main.py` (`.../notion/notes`, `/history`, `/refresh`) |
| CLI parity | `agent_platform/apps/cli/__main__.py` (`notion notes-status\|notes-history\|notes-refresh`) |
| Tests | `agent_platform/tests/test_notion_notes.py` |

## How to use it (actual commands)

Cached read — any owner, member or viewer of the workspace, no provider call:

```powershell
python -m agent_platform.apps.cli --json --workspace <ws> notion notes-status <run_id>
python -m agent_platform.apps.cli --json --workspace <ws> notion notes-history <run_id> --after 0 --limit 20
```

Manual bounded refresh — workspace owner **and** the configured shared-credential
(coordinator) owner. Body must be absent or `{}`; a repeated click coalesces onto
the one queued job:

```powershell
python -m agent_platform.apps.cli --json --workspace <ws> notion notes-refresh <run_id>
```

Preconditions enforced before anything is queued: the binding is configured,
enabled and `READY`; the run exists in this workspace; the run's page is
acknowledged in the run mirror. Each failure refuses with an explicit message and
creates no job row.

## Semantics an operator can rely on

* **Import only.** The provider port used here declares two read methods
  (`assert_job_active`, `get_run_notes`), so no code path in this slice can write
  to Notion.
* **Lossless observed history.** Every distinct observation is appended as a
  revision with its own source (`text`/`empty`/`diagnostic`), completeness,
  truncation flag, mention count, observation time and page editor/time. A repeat
  read, a restart and a page-editor/time-only change deduplicate; a revert is a
  new revision, not a rewrite.
* **Complete empty vs absent vs partial.** A complete empty value clears the
  current text with a recorded `empty` revision. A missing property, a wrong
  property type or a partial/oversized read is a labelled refusal or a diagnostic
  revision and never replaces the last complete revision, so a provider-side
  truncation can never look like a human deletion.
* **`page_editor_id` is the page editor, not the notes author.** No author is
  recorded or inferred, and no provider user is mapped to a team identity
  (`notes_author` is always `unknown`).
* **Bounds.** The platform's own 8000-character note bound is reused; the request
  history page is bounded to 1..100 (default 20); one job is bounded to 50 s of
  provider work with 3 attempts and bounded backoff, and a failing import never
  blocks the runner or another workspace.
* **Redaction follows the released log precedent**: imported text is redacted
  automatically on import, never refused merely for looking like a credential;
  `NOTION_NOTES_UNSAFE` is reserved for residual-pattern failures.
* **Durable conflict, never recomputed.** The accepted remote revision and the
  platform revision it was imported against are recorded together. A later change
  on both sides is reported once with both baselines and is never re-derived
  after the baseline moves; two-sided edits with no shared text are reported as
  divergence, not as a merge.
* **Permission re-check.** The requesting owner is captured server-side and
  re-checked in the lane before any provider I/O, so a role revoked while the
  import waited in the queue is refused without spending the shared credential.
* **Cache is free.** A status or history read performs no provider call, queues no
  job and writes no row; a cross-workspace run id and a workspace an actor cannot
  see are both indistinguishable from a missing one (404).

## What is still open

* A **live** user edit in Notion followed by a real read is not proven here: the
  current provider allowance is 0, and every case above runs against local
  fixtures over real temp SQLite files and the real service/lane/API.
* No GUI handoff is claimed. No export, comments import, author mapping or
  automatic polling exists. M5 overall remains open.
* The Notion provider version pinned by the transport is `2026-03-11`; a page
  response that cannot return the `Notes` value in full (at the documented
  25-mention limit, or an `incomplete` request status) is treated as *not
  complete* rather than being silently truncated.

## Reproducing the checks

```powershell
python -m pytest agent_platform/tests/test_notion_notes.py -q -rf
python -m pytest agent_platform/tests/test_workspace_backup_compat.py agent_platform/tests/test_notion_logs.py -q -rf
```

The v11 workspace step is additive: version 9 and 10 workspaces still open and
migrate forward (`SUPPORTED_WORKSPACE_VERSIONS = (9, 10, 11)`), a v11 archive
restores with its imported notes history intact, and a future version is refused.
