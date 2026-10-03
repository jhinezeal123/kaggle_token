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
- Every declared text field of that evaluation (`schema/version/metric/dataset/split/scope/
  synthetic_data_policy`, and `direction`) must be a string with real non-whitespace content; the seed
  stays a bounded integer. An optional `metrics` list must be a non-empty list of strings that contains
  the registered `metric`. A `data` declaration that explicitly names `notebook_type` must name
  `TRAINING`; omission stays valid because the existing admission-required synthetic identity derives
  the type from the request task kind. All of these are refused before any run or job row exists.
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
- The Training **proposal** result schema pins `checkpoint_validation: structured-record-v1` in the
  manifest, so a declared `checkpoint` artifact must also be a real checkpoint record, not merely a
  file labelled with that kind. `execution/runner.py` resolves and reads the bounded artifact bytes and
  accepts the record only when the JSON carries a structured `state` object, the canonical
  `json.dumps(state, sort_keys=True, separators=(",", ":"))` hash matches its recorded `sha256`, the
  `code/data/evaluation/compatibility` pins equal the manifest pins, the recorded Python environment is
  compatible with the pinned runtime under the existing rules, and `step` is a bounded integer inside
  the pinned step budget. **Every** declared checkpoint-labelled artifact is validated this way — a
  checkpoint history is allowed and at least one record is required — so an earlier malformed or forged
  record can never be hidden behind a later valid one. This is enforced **before** any success result
  exists, and again by the shared `validate_result` path that output collection re-runs, so a malformed
  or forged success checkpoint cannot be recorded as `SUCCEEDED`. This is structural checkpoint
  acceptance only: it makes no claim about the mathematical correctness of the generated model state,
  and built-in declared workloads and ETC output rules are untouched.
- Checkpoint promotion on cancellation/failure/timeout keeps its existing proven-termination and
  receipt rules unchanged; success acceptance is not inferred from that failure-only path, and
  resuming a checkpoint still re-checks runtime compatibility through the existing resume rules.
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
supervisor subprocess, deterministic offline fixture runtime for the three research roles). Durable
receipts, including the pre-fix falsification and the exact commands, are under
`%TEMP%\training-proposal-checkpoint-review\`:

- `baseline-falsification.txt` — against the reviewed pre-fix source, a genuinely admitted Training
  proposal whose main returned a finite `mse` and declared a checkpoint artifact with a missing
  `state`, a forged-but-rehashed `code_sha256` pin, or a `3.0.0` runtime was accepted with
  `RunStatus.SUCCEEDED`, and the loose contract-field cases were accepted instead of refused.
- `final-acceptance.txt` — after the fix: `test_proposal_training_runs.py` 37 passed;
  `test_proposal_runs.py` + `test_research.py` + `test_architecture.py` 31 passed;
  `test_workbench.py -k "training or checkpoint or resume or preflight or subtype or legacy"`
  16 passed, 56 deselected. Exit code 0 for every command.
- `baseline-multi-checkpoint.txt` — against `bc23e56`, one admitted/executed run declaring a malformed
  checkpoint **first** and a genuinely valid one **last** was accepted with `RunStatus.SUCCEEDED`
  (only the last record was validated) while the two-valid-record control passed.
- `final-multi-checkpoint-a.txt` / `-b.txt` / `-c.txt` — after validating every record: 39 passed,
  31 passed, and 16 passed/56 deselected, exit code 0, each receipt written in one explicit UTF-8
  encoding with the child pid, creation time, deadline of 600 s and the real OS exit code.

The three malformed/forged checkpoint variants now fail with no `output/result.json`, and the
contract-field cases are refused with zero runs and zero pending jobs. The Processing proposal path is
unchanged: `test_proposal_runs.py` and `test_research.py` stay green unedited, the label-only
`task_kind="TRAINING"` request is still refused with `400` and zero runs/jobs, and the reviewed
Processing runner reference serializes to the same bytes
(`sha256 4F6EA8D387ABFEB9D5F1C7E2BFED72C25912D23A9220A962D7F5BB3964BADEDF`).

## Files

`application/research_service.py`, `application/run_execution_service.py`, `apps/api/main.py`,
`execution/bundle.py`, `execution/runner.py`, `infrastructure/persistence/bundle_store.py`,
`ports/research_outputs.py`, plus the new `tests/test_proposal_training_runs.py`. The source-review
follow-up adds the opt-in checkpoint requirement in `execution/bundle.py` + `execution/runner.py` and
the contract-field validation in `application/research_service.py`, with its cases in the same test
module.
