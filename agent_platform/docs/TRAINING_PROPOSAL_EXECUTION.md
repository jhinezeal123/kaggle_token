# Training proposal execution (explicitly synthetic local CPU checkpoint)

Status: incremental software checkpoint. It does not claim M3/M4 completion, live agent
training, competition-data training, or proposal-checkpoint resume.

## What is enabled

An owner-approved **TRAINING** research proposal (`POST /v1/workspaces/{ws}/requests/{rid}/run`
with `{"confirm": true}` and an `Idempotency-Key`) now produces a pinned local run instead of only
the Processing contract:

- recipe `training.linear_synthetic` (the existing binary recipe identifier, no new registry),
  `notebook_type TRAINING`, `task_subtype Training`;
- the saved proposal source is the workload (`research-proposals/<req>/workload.py`), pinned by
  `source_sha256`/`diff_sha256`/`context_sha256`;
- the existing four-cell notebook template, protected harness, preflight, result and artifact
  contracts, the existing `LocalNotebookEnv`/supervisor and the existing checkpoint promotion path;
- `data_path`/`data_path_sha256` are `None`: the bundle declares `inputs.kind = "synthetic"` with no
  input files, so no dataset bytes are read.

## Invariants enforced at approval, at queue dispatch and at bundle creation

- Owner-only, completed, `propose_only` TRAINING request pinned to the same workspace/baseline, with
  `metrics_allowed true` and a pinned evaluation that equals the current workspace evaluation contract
  (all nine keys: `schema/version/metric/direction/dataset/split/scope/seed/synthetic_data_policy`).
- Stored report must still be static-only (`source_executed false`, `runtime_verified false`,
  `measured_run_id null`); a proposal never gains runtime evidence before it actually runs.
- Refused: dataset `path` or Processing-style `expected_outputs`, `official_score true`, baseline
  `dependencies`/`source_files`, a non-`training.linear_synthetic` baseline recipe, a mutated proposal
  source/diff, a drifted workspace evaluation/data contract, malformed or unbounded
  `steps`/`seed`/`learning_rate`/`step_delay_seconds`, and any non-owner approver.
- Queue dispatch rebuilds the spec and requires exact equality with the persisted intent; resuming a
  proposal bundle stays refused inside `create_bundle` as defense in depth.
- Run evidence keeps the same key set: `source_executed true`, `measured_run_id` = the run,
  `comparability UNVERIFIED`, `official_score false`; `metrics_available` is `true` only for TRAINING,
  where it means "the pinned registered synthetic metric was measured", never an official or
  independently evaluated score. ETC proposal evidence is unchanged (`metrics_available false`).
- A result is accepted only when the registered metric is finite and no unregistered measurement is
  present, every declared artifact exists with a matching hash, and preflight passed; failure never
  produces `output/result.json`.
- Checkpoint promotion is unchanged: it requires proven process-tree termination plus a verified
  cancellation/failure/timeout receipt, a well-formed state hash and matching
  `code/data/evaluation/compatibility` pins.

## Explicitly deferred (not resumable yet)

A **proposal-sourced training attempt cannot be resumed** in this checkpoint. `POST
/v1/workspaces/{ws}/runs/{id}/resume` refuses it with `409` **after** launch authorization and
**before** any checkpoint read or any new intent/job. `bundle.py`'s resume guard is not the only
obstacle: `LocalBundleStore` reloads the current proposal bytes for a proposal bundle, and the queued
revalidation rebuilds a spec that cannot equal a resume spec carrying `resume_state`/`parent_run_id`/
`additional_steps`, so merely relaxing that guard would break provenance. The next checkpoint must
read the immutable parent bundle through the existing abstractions and never the mutable proposal
files. Direct declared-workload training resume is untouched and still covered by its existing tests.

## Outside this slice

Real competition-data training, dependency/wheel installation for proposals, remote (Kaggle)
generated-source execution, real agent/LLM calls, and any live provider budget. A run created this way
is comparable with another run only through the existing `comparison` rules: it stays **not
comparable** with a competition-data baseline because the pinned input bytes/data interpretation
differ, while remaining comparable with a matching synthetic baseline.

## Evidence

Focused verified runs (Python 3.12.3, pytest 8.4.2, temporary SQLite, real `LocalNotebookEnv`/
supervisor subprocess, deterministic offline fixture runtime for the three research roles):

- `python -m pytest agent_platform/tests/test_proposal_training_runs.py agent_platform/tests/test_proposal_runs.py agent_platform/tests/test_research.py agent_platform/tests/test_architecture.py -q` -> 48 passed
- `python -m pytest agent_platform/tests/test_workbench.py -q -k "training or checkpoint or resume or preflight or subtype or legacy"` -> 16 passed, 56 deselected
- `python -m pytest agent_platform/tests/test_api.py agent_platform/tests/test_launch_access.py agent_platform/tests/test_services.py agent_platform/tests/test_domain.py agent_platform/tests/test_sqlite.py -q` -> 54 passed

The Processing proposal path is unchanged: `test_proposal_runs.py` and `test_research.py` stay green
unedited, the label-only `task_kind="TRAINING"` request is still refused with `400` and zero runs/jobs,
and the reviewed Processing runner reference serializes to the same bytes
(`sha256 4F6EA8D387ABFEB9D5F1C7E2BFED72C25912D23A9220A962D7F5BB3964BADEDF`).

## Files

`application/research_service.py`, `application/run_execution_service.py`, `apps/api/main.py`,
`execution/bundle.py`, `execution/runner.py`, `infrastructure/persistence/bundle_store.py`,
`ports/research_outputs.py`, plus the new `tests/test_proposal_training_runs.py`.
