# N2 CORE — bounded automatic log-delta queue and the logs-aware binding lifecycle

This note documents the N2 CORE slice that was prepared in the local
`codex/notion-log-queue` worktree. It is **prepare-CORE, not a feature
completion**: nothing here is reachable from the product yet, no lane calls the
producer, and no macro item (M3/M4/M5 or the overall Notion log-mirror checkbox)
is marked by it. The wiring task — bootstrap dequeue, API/CLI/GUI surface and the
rate-gated tick — is still owned by the root and is deliberately absent.

## What the producer is

`NotionLogService.queue_changed_logs(*, limit=MAX_DELTA_CANDIDATES)` queues the
log delta of runs whose retained local logs moved past their acknowledged
sequence. It reads and queues only:

- it never touches the transport, never opens a job scope and never issues an
  HTTP request while merely deciding what to queue;
- it never raises for a workspace whose binding is missing, disabled, not READY,
  has no data source, or has no ACKed page mapping for the run — such a pass
  returns an empty result and does no work;
- one pass considers at most `MAX_DELTA_CANDIDATES` (10) runs and creates at most
  that many durable intents, in a single short workspace transaction.

`SQLiteNotionLogStore.ready_delta_run_ids(*, limit=10)` is the read-only view of
the same bounded candidate set, for diagnostics and for tests.

## The candidate query is narrow on purpose

A run is a candidate only when all of the following hold, evaluated inside the
workspace's own SQLite file:

| Condition | Source |
| --- | --- |
| the binding is enabled, `collection_state='READY'` and has a data source | `notion_mirror` |
| the run's page mapping belongs to the **current** binding revision | `notion_run_mirrors.binding_version` |
| that mapping is acknowledged (`create_state='ACK'`) with a non-null page id | `notion_run_mirrors` |
| the raw retained log maximum sequence exceeds the acknowledged sequence | `run_logs` via its `(run_id, sequence)` primary-key index |

Eligibility of the durable log row itself is equally narrow:

- a run with no log row yet (never synced) is eligible;
- a `SYNCED` row with a clean toggle phase is eligible when new logs exist;
- a `PENDING`/`RUNNING` row is eligible only while **its own queue intent is
  still unsettled** — `pending`, or `running` even with an expired lease, because
  `dequeue` re-claims exactly that row — and then it is *coalesced* rather than
  duplicated. No second job is ever created, whatever the lease says: the lease
  is fenced where it matters, at dispatch time, by the store's `begin`. The
  producer never revives, rewrites or cleans up that claim.

Everything else is excluded and untouched: `WAITING_USER` and `ERROR` rows,
a toggle phase of `SEND_INTENT`/`UNCERTAIN`/`WAITING_USER`/`ERROR`, any pinned
`pending_phase` (including a `PREPARED` batch), and a settled or absent intent (a
`PENDING`/`RUNNING` row whose job row is missing, `failed` or `done`). Those
shapes need an explicit owner decision, so the automatic path never re-sends,
never resets and never clears an ambiguity.

Ordering puts runs without an unsettled intent first, so a pass that finds only
runs that are already queued reports them as coalesced without creating anything.
That is what keeps a long workspace from starving its own remaining runs.

## Typed result

`DeltaQueueResult(candidates, queued, coalesced)` carries the run ids in query
order plus `queued_count`/`coalesced_count`. The caller can log or assert on the
result without reading any further state, and the lane will translate `queued`
into one durable `notion.logs.sync` job per run through the existing
`queue_sync` idempotence.

## Binding lifecycle is now logs-aware

`SQLiteNotionMirrorStore.configure` (the one shipped code path that changes the
binding revision) now treats run-log jobs exactly like the mirror jobs:

- a **pending** job of any Notion job kind — collection initialize, runs sync or
  logs sync — is retired with `last_error='Notion binding revision changed'` when
  the revision changes;
- a **running** job of any of those kinds refuses the change, including one whose
  lease already looks expired but which no worker has settled, so a dispatched
  remote write can never race a rebind;
- the durable log rows are never rewritten or deleted by a rebind. Pins, the
  acknowledged cursor, ambiguity evidence and old-revision history stay byte
  exact, and the automatic query only ever considers the new current ACKed
  mapping.

There is no `disable()` method in the shipped store: disabling is an
out-of-band `enabled=0` row update. The producer treats that state as "no
candidates", and any future disable entry point must reuse the same running-job
refusal — that remains a wiring-task item.

## Cost, stated honestly

- `LIMIT 10` bounds **the returned candidate list and the number of new intents
  per pass**. It does not bound the rows the query examines, and no `O(10)` read
  or wall-cost guarantee is claimed.
- The per-run delta check is a `MAX(sequence)` over `run_logs`, served by the
  covering primary-key index on `(run_id, sequence)`: there is no cumulative or
  unbounded scan of a run's log history and no per-log-line work anywhere.
- The real query plan (`EXPLAIN QUERY PLAN`, temp workspace at version 10) is
  `SEARCH m USING INDEX sqlite_autoindex_notion_run_mirrors_3 (binding_version=? AND remote_page_id>?)`,
  `SEARCH s USING INDEX sqlite_autoindex_notion_log_syncs_1 (binding_version=? AND local_run_id=?) LEFT-JOIN`,
  `SEARCH run_logs USING COVERING INDEX sqlite_autoindex_run_logs_1 (run_id=?)`,
  `SEARCH j USING INDEX sqlite_autoindex_jobs_1 (id=?)`, then
  `USE TEMP B-TREE FOR ORDER BY`. The pass may therefore visit every mapped run
  of the current revision before the limit applies: it is an **indexed scan over
  mapped runs**, not a hard ten-row examination.
- Measured locally on a temporary file with 100 mapped runs, 4000 retained log
  rows and 40 eligible runs: the raw candidate SQL ran at 0.35 ms median
  (1.31 ms max) and the full `ready_delta_run_ids(limit=10)` call, including the
  binding read, at 3.6 ms median (7.9 ms max). This is a read measurement on a
  local file only — no dispatch, no HTTP, no production SLO and no fsync of the
  queue transaction — and it is not a workload benchmark.
- That indexed mapping scan every ~10 s is accepted for the initial wiring.
  No generic cursor, new index or migration is needed, and none was added.

## Non-goals

- No provider call, no credential read, no schema change (workspace version 10
  is sufficient; there is no migration, drop or rewrite), no backup/export
  change, and no catalog change.
- No `disable()` method: the shipped store has no product path that flips
  `enabled`, and none is added here. Any future disable entry point must reuse
  the same running-job refusal — a wiring-task decision.
- Not implemented here: the lane dequeue and dispatch, the API/CLI/GUI surface,
  the rate-gated tick and workspace rotation. Until those land, a run's delta is
  queued only by an explicit owner `request_sync`.
