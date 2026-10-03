# Notion delta logs — operator note

Optional, owner-controlled mirroring of a run's **local log output** into one collapsed toggle on
that run's Notion page. It is part of the existing run mirror: the same binding, the same single
worker lane, the same integration token. It is **off until a binding exists**, and it never replaces
the local log.

## Where the truth lives

- `run_logs` in the workspace database stays the raw, authoritative record. A log sync **reads** it
  and never rewrites, truncates, reorders or clears it. Retention deletes old rows exactly as before.
- `notion_log_syncs` (workspace schema **10**, added as an additive step) holds one durable row per
  `(binding_version, run_id)`: the page it belongs to, the toggle block ID, the acknowledged local
  sequence, the pinned **redacted** batch, its SHA-256, its phase, the state, an error category and
  the required action. Nothing about a sync is kept only in memory.
- The pinned batch is the authority for what may be sent. It survives a restart, a retention prune
  of its own source rows, and a changed log generation byte-for-byte; a missing or unreadable pin
  fails closed with a static required action, keeping both the acknowledged position and the
  recorded intent instead of guessing what was sent.
- Nothing in this path touches `runs.status`, run metrics, results, artifacts, code, account policy
  or budgets. See [NOTION_RUN_MIRROR.md](NOTION_RUN_MIRROR.md) for the run-page mirror itself.

## Markers and captions

| Value | Shape | Meaning |
| --- | --- | --- |
| Toggle marker | `ailab:logs:<workspace_id>:<run_id>:v<binding_version>` | The one toggle this binding may append under. It is created as a `toggle` block whose text carries the marker; it renders **collapsed** in Notion, so the log stays folded until a reader opens it. |
| Batch marker | `<toggle_marker>:<first>-<last>:<generation digest>` | Identifies one batch by its local sequence range and the log-source generation it came from. |
| Part caption | `<batch marker> \| part <n>/<count>` | Every appended `code` block carries this caption, so a batch is provable block-by-block. |

Only **new** delta is read: `run_logs` with `sequence > acknowledged_through`. The highest remote
marker is never used as a local cursor, and an empty delta performs **zero** provider calls.

## One attempt, in order

1. **Fence** — the job must hold a live lease, the binding revision must match the running one, the
   binding must be enabled and `READY` at a non-empty data source, the run's page mapping must still
   point at this row's page, and the run must already have an acknowledged page. The same fence is
   re-proved immediately before **every** provider call, not only at the start: a binding change, a
   re-mapping or a lost lease stops the attempt with no further request and no durable write. The
   fence proves the *current* binding and mapping; it does not compare the data source against a
   separately persisted snapshot, because none is stored. A public re-configuration increments the
   binding revision and is caught; an out-of-band SQL edit at the same revision is not.
2. **Take the durable batch as authority** — if this run already has a pinned batch, that exact
   payload, range, marker and hash are used. It is never rebuilt from the retained rows, so new
   output, a retention prune or a changed log generation can neither alter nor empty what is sent.
   A new batch is built only when there is no pending intent at all, and once pinned it is immutable:
   a different batch is refused rather than overwritten, even while it is still `PREPARED`.
3. **Redact first (new batches only)** — the whole selected batch is joined and passed through the
   project's existing fail-closed credential gate *before* anything is hashed or sent, and the
   batch boundary is checked first (see *What redaction does and does not guarantee*). If any
   residue survives, or a credential may continue past the end of this batch, the batch fails
   closed: nothing is pinned, nothing is sent, no position moves.
4. **Pin** — the redacted batch, its marker and its SHA-256 are written to `notion_log_syncs`.
   Retention warnings belong to this step only; a batch that was already pinned never acquires one.
5. **Resolve the toggle** — a bounded child read looks for the marker. Exactly one usable `toggle`
   may be adopted; two markers, a marker on a different block type, a moved toggle or a page whose
   child list is longer than the bounded read can verify stops the attempt with a required action
   instead of writing anything. Otherwise the toggle is created, and its exact ID is read back and
   verified.
6. **Persist intent, then write** — `SEND_INTENT` is committed, the live lease is renewed, and only
   then is the APPEND request issued.
7. **Read back by exact ID** — every created block is re-read and compared with the pinned parts
   (type, language, caption, text, parent, trash state), and the whole pinned payload is re-hashed.
   Only a complete, matching batch advances `acknowledged_through` to the batch's last sequence.
8. **Settle** — the acknowledgement is read back first; if it is refused, nothing is finished and no
   continuation is queued. Then one bounded local read (`limit=1`) decides the next step: more
   retained records queue a durable continuation, otherwise the run is reported `SYNCED`. A batch
   that is still unresolved refuses to settle at all, so an unresolved intent can never be cleared
   by finishing.

## Ambiguity is never retried blindly

A timeout, disconnect, 5xx, worker restart or unreadable 2xx response leaves the batch in
`SEND_INTENT`/`UNCERTAIN`. The next attempt **only reads back**: it may acknowledge a batch it can
prove is present, and otherwise parks for a person. A bounded scan that finds nothing is *not*
proof that the earlier write did not land, so an absent batch stays ambiguous. Reconciliation
requires a **complete** scan of the toggle: when the child list is longer than the bounded read can
cover, the attempt fails closed and asks for a person instead of inferring anything from the part it
saw. A toggle that has accumulated more than the bounded two pages of blocks therefore cannot be
reconciled automatically — that historical shape is an explicit limitation, not a claim of full
pagination coverage; the required action names it and an owner has to archive old blocks or start a
new binding revision.

The only way out of an ambiguous phase is the explicit owner recovery
(`confirm_absent`, recorded with a bounded, single-line, non-sensitive reason). It is serialized
against running work: a background attempt that is still running refuses recovery (even when its
lease looks expired, because only the worker holding the claim may settle it), a phase that may
already have been dispatched (`SEND_INTENT`) is refused rather than reset, and a changed, disabled
or re-mapped binding is refused. It resets only the specific `UNCERTAIN` phase, keeps the pinned
bytes, records the reason, performs **no** provider call and never rewrites a claim. A generic
recovery can therefore not turn an in-flight ambiguity into a resubmission.

| State | Meaning | Required action |
| --- | --- | --- |
| `OFF` | No binding, or the cached row belongs to a superseded revision. Handles of an older binding are not shown. | Nothing, or enable/initialize the run mirror. |
| `PENDING` / `RUNNING` | A durable attempt is queued or running. | Nothing. |
| `SYNCED` | The acknowledged range matches the retained local log. | Nothing. |
| `WAITING_USER` | A bounded condition needs a person: duplicate or wrong-type toggle, incomplete page or toggle scan, unresolved toggle create or append, partial/altered batch, unreadable target, no insert capability, missing page, missing or unreadable pinned batch, refused acknowledgement, credential fragment split across the batch boundary. | Follow the recorded required action, then sync again. |
| `ERROR` | A definite provider rejection that will not succeed by retrying. | Follow the recorded required action. |

Failure categories are static and small (`NOTION_LOG_DUPLICATE_TOGGLE`, `NOTION_LOG_TOGGLE_MISMATCH`,
`NOTION_LOG_TOGGLE_MOVED`, `NOTION_LOG_TOGGLE_TYPE_MISMATCH`, `NOTION_LOG_SCAN_INCOMPLETE`,
`NOTION_LOG_TOGGLE_UNRESOLVED`, `NOTION_LOG_TOGGLE_UNVERIFIED`, `NOTION_LOG_BATCH_PARTIAL`,
`NOTION_LOG_BATCH_MISMATCH`, `NOTION_LOG_BATCH_UNREADABLE`, `NOTION_LOG_BATCH_UNRESOLVED`,
`NOTION_LOG_BATCH_UNPINNED`, `NOTION_LOG_ACK_REFUSED`, `NOTION_LOG_SETTLE_REFUSED`,
`NOTION_LOG_PAGE_MISMATCH`, `NOTION_LOG_PAGE_IDENTITY_MISMATCH`, `NOTION_LOG_MARKER_CHANGED`,
`NOTION_LOG_FENCE_LOST`, `NOTION_LOGS_REDACTION_UNSAFE`, `NOTION_LOGS_BATCH_TOO_LARGE`,
`NOTION_LOG_CALL_BUDGET`, `NOTION_FORBIDDEN`, `NOTION_NOT_FOUND`, `NOTION_BAD_REQUEST`,
`NOTION_RATE_LIMITED`, `NOTION_LOGS_INTERNAL`). A stored category carries a fixed operator
sentence; no response body, exception text, token or cookie is ever recorded or printed.

## What redaction does and does not guarantee

Read this as a bounded, fail-closed gate, **not** as universal secret detection.

What it does: the whole selected batch is redacted in one pass, so a credential that straddles two
stored records or two code blocks *inside* that batch is matched and removed before the payload is
hashed, pinned or sent. Both the introducer and its value have to be inside the same batch for that
to work, and the residual gate then refuses a batch that still looks credential-shaped.

What it cannot do: a credential whose introducer is in one batch and whose value continues in the
next one. Redaction covers one batch, so the next batch would receive an unlabelled fragment that no
rule can recognize — and it also cannot be proven absent. The boundary is therefore handled
explicitly, before any redaction, hash, pin or request, on freshly constructed batches only:

- a `-----BEGIN … PRIVATE KEY-----` header whose matching `END` is not inside this batch (including a
  header that looks cut off at the end of the last record),
- a credential introducer with nothing usable after it at the end of the last selected record
  (`Authorization:` / `password=` / `"api_key":` / a bare `Bearer` / a quoted key such as
  `"client_secret"`),
- an introducer that does carry a value this batch redacts, when one bounded lookahead read (the next
  three retained records, local only) shows the value continuing as an unlabelled opaque run.

Any of those parks the run as `NOTION_LOGS_REDACTION_UNSAFE` with a static required action, **no**
provider call, **no** pin and **no** acknowledged position moved. The same records are reselected
next time, so a labelled prefix is never acknowledged while its continuation is left for the next
batch. Remove or trim the content, and the run proceeds.

Bounded means bounded: a continuation shorter than eight ordinary token characters, or a credential
that begins with no recognized introducer at all, is below what these rules claim to detect — the
residual gate is the only backstop there. Ordinary credential-free logs, including text such as
`max_tokens=512`, are unaffected and keep progressing across batches.

## Bounds

| Bound | Value | Why |
| --- | --- | --- |
| Records per batch | 50 | Keeps one attempt inside the job budget. |
| Redacted characters per batch | 16 000 | Caps the request payload before partitioning. |
| Code blocks per batch | 8 | Each part is a separate block, so a batch stays inside the documented 100-child request limit. |
| Characters per block | 2 000 | Notion's rich-text limit, counted the way Notion counts it: a non-BMP code point is **two** units, in the app and at the transport boundary alike. |
| Provider calls per attempt | 16 | A bounded number of *service* calls; a child-list call may itself issue up to 2 HTTP requests, so at most 32 HTTP requests per attempt. |
| Per HTTP request | one job deadline | Every internal request re-checks the lane's 50 s job deadline (10 s finalization margin) and its own request timeout, and a cancel/lease guard bounds the scope; the counter alone is never the only bound. |
| Page/child reads | 2 pages | Uniqueness, presence and absence that cannot be proven inside the bound park instead of writing. |
| Boundary lookahead | 3 retained records, local only | One bounded read to see whether a credential value continues past the batch; never a history scan, never a provider call. |
| Job seconds | existing lane budget (50 s, 10 s finalization margin) | This path adds no lane of its own; a continuation is a new durable job. |

Retention gaps are **explicit**: when the acknowledged sequence has fallen out of the retained
window, the batch starts with a bounded warning naming the missing range and stating that earlier
output is not claimed complete. The cursor only ever advances over a range that was acknowledged.

## Access and permissions

No new permission, credential, endpoint or integration is introduced. This uses the already-bound
Notion connection through the existing transport; the page must be shared with that integration and
must allow inserting content. A page the connection cannot read, or a workspace plan that refuses
inserts, parks with the matching required action — no UUID-only access to foreign pages is attempted.

## Wiring status in this slice

The persistence store, port, application service and transport methods are implemented and tested
against temporary SQLite files, a local fake transport and a recorded (never issued) HTTP boundary.
Deliberately **not** part of this slice:
the worker-lane line that dequeues `notion.logs.sync`, the API/CLI/GUI surface, and any scheduled
automatic sync. Until that wiring lands, nothing enqueues a log-sync job on its own and no Notion
page is touched.
