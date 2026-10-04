# Measured request reports

One read-only route answers what the runs approved from a research request actually measured:

```text
GET /v1/workspaces/{workspace_id}/requests/{request_id}/executions
```

It is derived from persisted workspace rows plus the evidence those runs collected. It never
launches, submits, cancels, retries, reconciles or writes anything, and it never re-reads proposal,
source or dataset files.

## Query parameters

| parameter | type | default | notes |
|---|---|---|---|
| `reference_run_id` | string, 120 chars max | none | optional persisted run id to compare each successful attempt against; unknown or cross-workspace ids are `404` before any detail is returned |
| `after` | string, 200 chars max | none | opaque page cursor; pass `page.next_after` from the previous response; malformed values are `422` |
| `limit` | integer 1..100 | `25` | scanned run rows per page; fewer valid attempts may be returned |

Access is the same workspace access as every other read route. No URL parameter carries a
credential, and nothing here changes roles, grants or accounts.

## Response shape

Top level: `kind` (`measured_execution_report`), `narrative` (`false`), `source`, `workspace_id`,
`request`, `page` (`limit`, `after`, `returned`, `truncated`, `next_after`), `attempts`,
`comparison`, `integrity`.

* `request` repeats the request identity with `proposal_report_unchanged: true`, the proposal
  report itself and a `stages` count/last summary, all exactly as stored. A proposal report is
  never a measured score; this route only reports it.
* `attempts[]` describes the persisted runs whose frozen provenance pins belong to this request,
  oldest first, each with `measured`, `metric`, `reasons`, `scope`, `provenance`,
  `collected_evidence`, `artifacts` and its own `comparison`.
* `integrity.unlinked_mismatched_rows` counts rows that carried this request id but failed the
  pinned provenance checks; those rows are never described in `attempts`.

## Which runs are linked

A run is listed only when its persisted, immutable metadata agrees with what the saved request
released: workspace, pinned baseline, approver, `context_sha256`, `diff_sha256`, the bundle's
`source_sha256`, the data spec pin and the task contract (Training: synthetic recipe, no data
path, null data pin, evaluation equal to the request's; Processing: outputs-only contract with the
pinned data path and digest). These are comparisons of saved metadata, not fresh re-validation of
the files behind those digests, so a linked attempt stays linked after its proposal or dataset file
is gone.

## When an attempt is measured

`measured: true` needs all of this on the persisted run row: terminal success with a collected
execution record whose receipt metadata is well formed; every required artifact kind present with
well-formed digest and size metadata; and a finite registered metric in the persisted metric map
whose name is exactly the frozen evaluation metric and whose value equals that map entry.

Training runs are measured this way. Processing runs are `outputs_only`: their persisted output
metadata is reported but they carry no registered score, so they stay unmeasured.

Otherwise `measured` is `false`, `metric` is `null`, and `reasons[]` names the exact fact, for
example `no_collected_execution_record`, `required_artifact_metadata_invalid`,
`artifact_inventory_incomplete`, `run_records_a_failure_message` or
`persisted_metric_claim_mismatches_frozen_evaluation`. A row that claims a metric its frozen
evaluation does not register keeps that claim visible in `persisted_metric_claim` but is never
scored. Active, failed, cancelled, uncertain and malformed evidence therefore produce no measured
metric and no verdict.

## Comparison

With `reference_run_id`, every successful Training attempt of the request is compared against that
reference through the existing `compare_runs` rule. Both operands must be measured under the rule
above; otherwise the state is `not_comparable` (or `no_comparable_attempt` in the summary) with
`verdict: null` and a reason. A self-reference, a non-Training operand or a reference that is not
measured yields no verdict. Without `reference_run_id` no reference is assumed and no verdict is
produced.

## Paging and history scans

A page can legitimately return zero attempts with a non-null `page.next_after`: a run belonging to
another workspace never becomes a cursor, while a same-workspace row that failed the provenance
checks can be the bounded-scan cursor that advances the page, without emitting any of its details,
metrics or verdicts. Continue with `after=page.next_after` until `truncated` is `false`.

The artifact inventory is bounded at `artifacts.inventory_limit` (500). When `inventory_complete`
is `false` the completeness of the collected outputs is unknown: `missing_required_kinds` is not
asserted and no success, score, verdict or silent pass is claimed from that list.

## How to try it

```bash
# API base URL your local CLI already uses: python -m agent_platform.apps.cli config --set-api <url>
curl -s "$API/v1/workspaces/<workspace_id>/requests/<request_id>/executions?limit=25"
curl -s --get "$API/v1/workspaces/<workspace_id>/requests/<request_id>/executions" --data-urlencode "reference_run_id=<run_id>"
curl -s --get "$API/v1/workspaces/<workspace_id>/requests/<request_id>/executions" --data-urlencode "after=<page.next_after>"

# The scoped CLI prints this route's JSON unchanged. --json, --api, --workspace and --project are
# the existing global flags and stay before the command; the subcommand has no flags of its own
# beyond the three route parameters:
python -m agent_platform.apps.cli --api "$API" --workspace <workspace_id> --json request executions <request_id>
python -m agent_platform.apps.cli --api "$API" --workspace <workspace_id> --json request executions <request_id> \
  --reference-run-id <run_id> --after '<page.next_after>' --limit 25
```

These examples assume the coordinator's local loopback/local mode or an already authorized team
session; the cursor is passed with `--data-urlencode` because it contains `+` and `|`. The CLI
percent-encodes both the path ids and the cursor itself, so the cursor is passed literally, never
pre-encoded.

`--limit` defaults to `25` and is accepted only from 1 to 100; `--reference-run-id` is 1 to 120
characters and `--after` is 1 to 200, and anything outside those bounds or not an integer is
rejected before any request is sent. An unknown or cross-workspace reference and a malformed cursor
come back as the CLI's ordinary API error on its existing exit path, with the server's own message.
One invocation performs exactly one `GET`: it writes no report, no project config and no database
row, and it never recomputes a metric or a verdict client-side. The route stays available over
`curl`, and the CLI already exposes `requests list`, `request show`, `runs list`, `run show` and
`run artifacts` for the same workspace.

## Tested source and limits

* Source revision `385ec5b6ed29d5efa6258813b4e9cb9c1ab401fe`; this feature's six source blobs are
  byte-identical in the integrated revision. Full local platform suite: **669 passed, 4 skipped**.
  Focused measured-report file plus the architecture boundary check: **30 passed**.
* The 4 skips are pre-existing environment limits, not passes: Windows symlink creation is
  unavailable (`tests/test_accounts.py`, `tests/test_backup.py`), the POSIX-only cancellation
  containment test is skipped on Windows (`tests/test_workbench.py`), and the optional exact-pinned
  W&B SDK test is skipped because `wandb` is not installed (`tests/test_tracking.py`).
* The Training runs behind these facts are local synthetic proposals, owner-approved, executed on
  this machine's CPU. No remote, Kaggle, GPU/TPU, paid provider or real agent runtime produced any
  measurement reported here, so those live gates stay open.
