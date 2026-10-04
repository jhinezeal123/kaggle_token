# Notion human notes: read-only import of a run's team notes

Status: **import-only**, cached/read-only, manual bounded refresh. Two-way export,
comments, author mapping, automatic polling and any Notion write are **not**
implemented and **not claimed**. No live Notion read or write was performed while
building or verifying this slice.

Review-fix note (same write set, no new surface): the durable dedup rule, the
fail-closed captured-actor check, the per-job ownership fence, the explicit
partial-shape and unknown-item-type handling, the cheap comment watermark and the
provider-UUID handle validation described below were added in response to an
independent review of this slice; each has its own regression test, and each was
first shown to fail against the previously committed code.

## What this is

One mapped run page has a team-owned rich-text property (`Notes`) and a discussion.
This slice imports that human text and one bounded page of that discussion into the
workspace as **data**: through a cached projection and an append-only local revision
history, with an explicit, owner-triggered, bounded refresh. It never overwrites the
platform's own `runs.notes`, never touches `comments`, run status, metrics or intent,
and it never writes to Notion.

| Layer | File |
| --- | --- |
| Ports/contracts | `agent_platform/ports/notion_notes.py` |
| Local semantics | `agent_platform/application/notion_notes.py` |
| Durable store + queue | `agent_platform/infrastructure/persistence/notion_notes.py` |
| Provider read (read-only) | `agent_platform/infrastructure/notion_transport.py` (`get_run_notes`, `get_run_comments`) |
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
  read — a second click, a re-queued retry, a restart — appends nothing when the
  observed value is identical to the **latest observed** revision, whether that
  latest entry is the accepted text or a partial diagnostic; a page-editor or
  page-time-only change deduplicates too. A revert to an earlier value, or a value
  observed again after a diagnostic, is a real transition and is appended: no
  global uniqueness rule can silently drop it.
* **Complete empty vs absent vs partial.** A complete empty value clears the
  current text with a recorded `empty` revision. A missing property, a wrong
  property type or a partial/oversized read is a labelled refusal or a diagnostic
  revision and never replaces the last complete revision, so a provider-side
  truncation can never look like a human deletion. An explicit partial declaration
  is honoured wherever the response can carry one — a page-level or property-level
  `request_status` of `incomplete`, a `has_more` flag on the value, the documented
  25-mention limit — and a rich-text item whose type this reader cannot account for
  is treated as unreadable rather than being flattened into an empty value.
* **One owner per imported run.** An attempt may only begin and advance the state
  of the exact durable kind whose stored payload names its own binding revision and
  run, and only while the state row is unassigned or assigned to that same job. A
  valid claim of another job — an older attempt that returns after a newer refresh
  click, a different kind, a different run — neither reads the provider nor touches
  the row, so a superseded import can never overwrite the newer intent.
* **A cached read never touches comment bodies.** The local conflict baseline is
  the run's own bounded note text plus a cheap watermark of **this app's own** local
  `comments` table — its append-only history (count, insertion order, latest
  timestamp) served from the existing `comments(run_id, created_at)` index. That
  table is created by this app and offers no edit or delete operation, so every
  supported local append changes the marker; the Notion API's own comment endpoints
  (which do have update and delete routes) are not this surface and are not read
  here. Comment bodies are never read or parsed by a status read, so polling the
  cached state stays cheap however long the discussion grows.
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
* **Permission re-check.** The requesting owner is captured server-side (the API
  always records the authenticated actor on the queued job) and re-checked in the
  lane before any provider I/O. A role revoked while the import waited in the
  queue, and a job that reaches the lane with no usable captured actor at all, are
  both refused with an explicit category and zero provider calls, so neither can
  spend the shared credential.
* **Validated handles only.** A page handle is only ever used after it validates as
  a provider UUID, both before any provider path is built and when the cached
  handle is projected; an acknowledged run mirror whose page handle is not a
  well-formed UUID refuses the refresh instead of reading or displaying it.
* **Cache is free.** A status or history read performs no provider call, queues no
  job and writes no row; a cross-workspace run id and a workspace an actor cannot
  see are both indistinguishable from a missing one (404).

### Imported Notion comments (same refresh, same snapshot)

* One bounded comments read happens in the **same** `Refresh Notion notes` job as the
  notes read: one page of at most 25 comments, no cursor is followed, and no extra
  job, table, endpoint or poller exists. A cached status or history read still
  performs zero provider calls.
* The connection's **read comment capability is off by default** in Notion; without
  it that endpoint answers 403. That is never reported as "no comments" and never as a
  complete snapshot: the notes that were read stay visible as a labelled **partial**
  diagnostic whose reason is the provider's own category (`NOTION_FORBIDDEN`) and whose
  action is the capability one. When an accepted snapshot already exists it is kept
  unchanged and the run's state carries the reason (`WAITING_USER` with an explicit
  action, or `PENDING` when the read is retryable).
* Each imported line shows the provider's own comment ID, its external author handle,
  its created (and edited) time and the bounded body text. That handle is never mapped
  to, or guessed as, a platform member or display name, and the body is text, never
  HTML: imported discussion text never becomes an instruction, run state, metric,
  approval or run-owner change.
* Provider contract: `GET /v1/comments` —
  <https://developers.notion.com/reference/list-comments> — **returns un-resolved
  comments only** and requires the connection's read-comment capability. Resolved
  threads are never listed by that endpoint, so the imported discussion does not cover
  them, and the section is labelled `unresolved` for that reason: a complete snapshot
  still never claims to cover every comment on the page. A discussion longer than one
  page is labelled `first N, more available in Notion`, and an entry the adapter could
  not read is counted as `N entries omitted`, so the section never reads as the whole
  discussion either.
* The discussion shares the notes bound, and the snapshot never hides what it could not
  hold: when the whole section does not fit, the stored value keeps the notes excerpt,
  keeps as many comments as fit, states the count it really holds (`K of N shown`,
  never the read count) and ends with a truncation marker that is **never** dropped —
  not even when the notes excerpt already fills the 8 000 characters, in which case the
  notes excerpt gives up the few dozen characters the marker needs. A comment body longer
  than the 2 000-character per-comment bound is labelled `body truncated`. Every one of
  those cuttings sets both `complete=False` **and** `truncated=True` on the observation,
  because the platform's own bound is what cut the value, and it is stored as a labelled
  bounded diagnostic (`NOTION_NOTES_COMMENTS_OVERSIZED`) that never replaces the last
  accepted revision.
* **A complete snapshot needs both sides complete.** `complete` is only true when the
  notes read is complete *and* the discussion the provider returned was fully held: a
  longer discussion (`has_more`, an `incomplete` list), an entry the adapter could not
  read (`N entries omitted`) or an unreadable discussion all make the observation a
  labelled partial diagnostic (`NOTION_NOTES_INCOMPLETE`, or the provider's own failure
  category) even when nothing of the platform's own bound was cut — that case keeps
  `truncated=False`, since the platform cut nothing. Notes-only pages are unaffected.
* Comments are read through `GET /v1/comments?block_id=…&page_size=25`; no cursor is
  followed, and comment bodies are redacted like any other provider text; a body that
  cannot be redacted is withheld rather than imported.

## What is still open

* A **live** user edit in Notion followed by a real read is not proven here: the
  current provider allowance is 0, and every case above runs against local
  fixtures over real temp SQLite files and the real service/lane/API.
* No GUI handoff is claimed. No export, author mapping or automatic polling exists.
  M5 overall remains open.
* The comments import is proven against local fixtures only. A **live** comments read
  with the connection's read comment capability enabled has not been performed here:
  the provider allowance is 0 in this checkout, so the documented 403 (capability
  unset), the paginated `has_more` case and the un-resolved-only filter are covered by
  local fixtures and by the official endpoint contract, not by live traffic.
* The Notion provider version pinned by the transport is `2026-03-11`; a page
  response that cannot return the `Notes` value in full (at the documented
  25-mention limit, an `incomplete` request status, or a `has_more` value) is
  treated as *not complete* rather than being silently truncated.
* The comment watermark covers **this app's own** local `comments` table (its
  create-only append surface), not the vendor API. If this app ever adds an edit or
  delete operation for its own comments, that marker must be revisited in the same
  change; the provider's comment update/delete endpoints are outside it either way.

## Reproducing the checks

```powershell
python -m pytest agent_platform/tests/test_notion_notes.py -q -rf
python -m pytest agent_platform/tests/test_notion_mirror.py agent_platform/tests/test_notion_logs.py agent_platform/tests/test_notion_log_queue.py agent_platform/tests/test_notion_log_wiring.py agent_platform/tests/test_workspace_backup_compat.py agent_platform/tests/test_backup.py agent_platform/tests/test_sqlite.py agent_platform/tests/test_api.py agent_platform/tests/test_tailscale_access.py agent_platform/tests/test_launch_access.py -q -rf
python -m pytest agent_platform/tests -q -rf
```

Measured on this branch, on this host (Python 3.12, pytest 8.4.2), with no
provider, token or live Notion call:

* `test_notion_notes.py`: **63 passed** (37.9 s wall).
* the ten related suites above: **270 passed, 1 skipped** (the skipped case is the
  pre-existing Windows symlink-escape test), real OS exit code 0, 206.9 s.
* the full suite `python -m pytest agent_platform/tests -q -rf`: **640 passed,
  4 skipped**, real OS exit code 0, pytest 608.4 s, wall 611.6 s, PID 10536,
  started `2026-10-04T03:39:21.2542938+07:00`, 900 s deadline honoured, and the
  six changed-file SHA-256 pins identical before and after the run. The 4 skips
  are the pre-existing environment limits (POSIX-only process-group containment,
  a missing exact-pinned W&B SDK, and Windows symlink creation being unavailable
  in two tests); they remain **unpassed**.
* the review fixes below were first falsified against the previously committed
  code: the same 20 new tests produce **18 failures and 2 passes** there (the two
  that pass guard behaviour that already existed and had to be preserved), and all
  20 pass here.

The durable run receipts — including the pre-fix falsification log, the PID,
process creation time, the 900 s deadline, UTF-8 stdout/stderr and the per-file
SHA-256 pins before and after each run — are private verification evidence kept
outside this repository checkout (under
`%USERPROFILE%\.codex\worktrees\notion-human-notes\.receipts`); they are not part
of the distributed repository.

The v11 workspace step is additive: version 9 and 10 workspaces still open and
migrate forward (`SUPPORTED_WORKSPACE_VERSIONS = (9, 10, 11)`), a v11 archive
restores with its imported notes history intact, and a future version is refused.
