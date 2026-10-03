# Training proposal execution (explicitly synthetic local CPU checkpoint)

Status: incremental software checkpoint. It does not claim M3/M4 completion, live agent
training, or competition-data training.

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
- Queue dispatch rebuilds the spec and requires exact equality with the persisted intent; a resumed
  child is instead re-derived from its frozen parent and must match that derivation exactly.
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

## Proposal-checkpoint resume

A proposal-sourced TRAINING attempt that stopped `FAILED` or `CANCELLED` **can** be resumed
(`POST /v1/workspaces/{ws}/runs/{id}/resume` with `{"additional_steps": N}`). The child is a new run
that continues the frozen parent; the live proposal directory is never read again, so editing or
deleting `research-proposals/<req>/workload.py`, the saved diff, or the workspace data/evaluation
contract after the parent stopped cannot change the resumed experiment.

- Admission requires the source owner (`requested_by`), the existing workspace write role and the
  existing launch authorization, plus a source run that is terminal `FAILED`/`CANCELLED` on the local
  provider under the synthetic local CPU TRAINING contract, a persisted terminal execution receipt in
  the same state, and at least one durable promoted checkpoint row whose stored metadata carries the
  `verified-after-process-tree-termination` receipt written by `collect_checkpoint`. A checkpoint file
  that merely exists under `output/` is never a candidate: only declared, promoted rows are. An
  attempt whose bundle holds a collected `output/result.json` envelope is refused — that envelope is
  written only for an attempt collection proved successful, so its presence beside a terminal failure
  receipt is contradictory; file presence alone is never success evidence and never rewrites the
  parent status.
- Every declared promoted row is re-read from the immutable parent bundle, checked against its stored
  hash and size, structurally validated with the shared `validate_checkpoint_record` (canonical state
  hash, pins, runtime compatibility, bounded step) and only then selected deterministically: the
  highest valid integer step wins, an identical canonical state may win a tie, and conflicting states
  at the highest step refuse. An earlier invalid declared record refuses the whole history even when a
  later one is valid. History is read in explicit pages of 100 artifact rows and refused once paging
  reaches 500 rows, so an exactly 500-row history is refused and 499 is the largest accepted history;
  that bound counts every declared artifact row of the attempt, not only the checkpoint-labelled ones.
- The read itself is bounded: the declared size must be an integer inside the single 20 MB
  structured-record limit before anything else, the real file size must equal it, and only then are
  the bytes read and re-checked against the stored size and hash. A replaced or oversized record is
  therefore refused from metadata and `stat` alone, without ever allocating its bytes.
- The child specification is the persisted parent intent copied verbatim plus exactly the resume
  envelope: `resume_state`, `parent_run_id`, `resume_bundle_ref`, `resume_manifest_sha256`, the
  inherited `logical_run_id`, and `config.steps` = selected step + `additional_steps`. No other field
  and no other config key may differ, and the parent bundle manifest must agree with the persisted
  parent intent (run id, recipe, notebook type, task subtype, workspace, experiment, config,
  evaluation, baseline, source path/hash, proposal pins, result schema).
- The budget stays the accepted proposal bound: the total target step count must be a JSON integer
  strictly greater than the selected step and at most 200, so a resumed attempt can never extend the
  bounded local CPU contract beyond its accepted limit. `additional_steps` is refused when it is a
  boolean, a string, zero, negative, or when the target leaves that bound; direct declared-workload
  resume keeps its own unchanged request bounds.
- `LocalBundleStore`/`create_bundle` rebuild the child from the frozen parent manifest: the proposal
  pin block, workload bytes, helper modules, inputs, harness files and wheels are copied from the
  parent bundle, and the live proposal/dataset reads are skipped entirely for a resume. Changing the
  current runner sources between parent and resume does not replace the parent's frozen harness.
- Queue dispatch re-derives the expected child from the durable parent and requires exact equality
  with the persisted child spec before any bundle or environment work, and the requester is re-checked
  against the durable parent, so a launch permission revoked before the queue is drained denies the
  actual start. A child admitted while queued keeps exactly one durable intent across a platform
  restart: replaying the same idempotency key and body on a new platform over the same catalog and
  artifact paths returns that same child with no second run, job or admission event, and the same key
  with different steps is still a `409` collision.
- The parent is never modified: its promoted checkpoint, status and evidence stay exactly as recorded.
  Kaggle/G1 gates still refuse any manifest carrying `parent_run_id` or `resume_checkpoint`, so this
  resume remains local-only.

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
module. The multi-checkpoint follow-up changes only `execution/runner.py` (every declared record is
validated) plus its two cases in that module and this document.

## Local integration onto `89d41ed` (final combined evidence)

The three Training commits were rebased onto the verified next base
`89d41ed1a2ab74b496cade461ceebb5de3b55ccd` (tree `b97b7e4641c673c5bfdd46cf5a9b37aa7becaea0`, N2's
published checkpoint; `origin/main` already pointed there, so no fetch was needed). The replay was
clean — no conflict, no guessed resolution — and the branch tip after the replay is
`e3f541a30223ffb47c6140675b5680acd01f204e` (tree `34b0eb3207042a9d40b3f513ccc58fdce4935f62`) before
this evidence commit.

Outside-delta preservation was checked byte-for-byte, not by inspection:

- The eight files N2 did not touch are identical to the reviewed pre-rebase blobs (git blob ids equal:
  `bbc45b2f…` research_service, `535655c0…` run_execution_service, `b9744b32…` bundle,
  `6dfec281…` runner, `5bf1bd1e…` bundle_store, `e475b2dd…` research_outputs, `60418e9f…` tests,
  `99528482…` this document).
- `apps/api/main.py` is the only intersecting file (N2 changed lines 24 and 628, this slice changed
  407 and 576). The changed-line set of the rebased `main.py` delta is identical to the pre-rebase one
  (0 differences) and N2's Notion log-command symbols are still present, so neither side was dropped.
- `git diff --name-status <base> HEAD` lists exactly this slice's nine files, and
  `git diff --check <base> HEAD` exits 0. The ETC runner reference is byte-identical
  (`sha256 4F6EA8D387ABFEB9D5F1C7E2BFED72C25912D23A9220A962D7F5BB3964BADEDF`, 1864 bytes).

Full platform suite, run once on the frozen rebased source through a guarded runner
(`python -m pytest agent_platform/tests`, Python 3.12.3, pytest 8.4.2, direct child process with
recorded pid 16344 and creation time `1791046759.24`, 900 s deadline, actual OS exit code, single
explicit UTF-8 receipt): **555 passed, 4 skipped, 1 warning in 414.97 s, exit code 0** — no
regression, no duplicate run (`full-platform-suite.txt`), recorded against HEAD
`e3f541a30223ffb47c6140675b5680acd01f204e` / tree `34b0eb3207042a9d40b3f513ccc58fdce4935f62` with a
clean working tree. The single warning is the pre-existing Starlette/httpx deprecation notice
from `fastapi.testclient`.

The four skips are environment-gated and unpassed, identified with their real reasons by a targeted
five-test run (`skip-identification.txt`, exit code 0) rather than by repeating the suite:
`test_posix_cancel_contains_runner_and_redirected_descendant` (POSIX-only; Windows uses the Job Object
path), `test_pinned_wandb_0300_private_scan_and_artifact_page_contract_without_network` (optional
exact-pinned W&B SDK), `test_kaggle_collector_output_path_rejects_symlink_escape` and
`test_backup_and_restore_reject_symlinked_managed_artifact_paths` (this Windows host cannot create
symlinks: `OSError` / `WinError 1314` privilege not held). The junction case that shares that area,
`test_proposal_adapter_rejects_same_root_windows_junction`, does run here and passed.

Two legacy root-level scripts, `test_proxy_pool.py` and `test_sessions.py`, are unchanged since the
initial snapshot and are not part of the platform suite; plain `pytest` at the repository root cannot
collect `test_proxy_pool.py` because `proxy.py:13` parses `sys.argv[1]` at import time, a pre-existing
script-style entry point. They were deliberately not re-run here.

Scope boundary of this evidence: the receipt distinctions above are historical and were left as they
were — `baseline-*.txt` still describe the pre-fix sources they were captured against, and the new
`final-multi-checkpoint-*.txt` / `full-platform-suite.txt` / `skip-identification.txt` receipts add the
post-fix and post-integration state. Remote or generated-dependency execution and real agent/CLI
training are still not claimed.

## Proposal-checkpoint resume (this checkpoint)

Resume of a stopped proposal-sourced TRAINING attempt now continues the frozen parent instead of being
refused; direct declared-workload resume and the Processing/ETC proposal path are unchanged. The
replaced refusal test was not softened: its ineligible-parent, no-intent and promotion-tamper
assertions are covered by the new cases below, and the promotion refusals it used to carry are kept in
`test_promoted_checkpoint_tamper_is_still_refused_at_collection`.

The shipped failure path only ever promotes `output/checkpoint.json` through `collect_checkpoint`, so a
real parent carries exactly one promoted row. Multi-record selection, tie handling and the
whole-history rule are therefore exercised with explicitly labelled declared fixture rows in a real
frozen parent bundle, and the pure selection helper is unit-tested with labelled fixture states; no
real multi-checkpoint promotion is claimed. The same labelling applies to the malformed rows that
prove the read bound.

The positive resume controls assert more than equal numbers: the fixture writes the start step and the
number of steps it really executed into its result payload and `report.json`, and the resumed child
must report that it began at the verified promoted step and executed only its additional steps, while
the uninterrupted control reports ten from zero. That proves the harness handed the admitted fixture a
usable continuation and that the fixture consumed it, without any claim about arbitrary generated
model correctness. Resume of a stopped attempt is also proven across a real platform restart, with the
live proposal source and workspace contract mutated and then deleted before the restart.

Honest limits of this checkpoint: the attempt's declared artifact rows are read in pages of 100 and
the review is **refused once paging reaches 500 rows** — an exactly 500-row history is refused, so 499
rows is the largest accepted history — and that bound counts every declared artifact row of the
attempt, checkpoint-labelled or not, which is far beyond anything the shipped producer can create; the
producer promotes only `output/checkpoint.json`, so exactly one promoted row is real and every
additional history record in the tests is a labelled fixture row; and the whole slice is local
synthetic CPU training only, with no remote, generated-on-provider, competition-data or
arbitrary-model-correctness claim.

### Receipts and commands (this checkpoint)

Every command ran through the same guarded runner that records the exact child pid, its creation time,
a wall-clock deadline, the real OS exit code and one explicit UTF-8 encoding per receipt, under
`%TEMP%\proposal-checkpoint-resume\`. The interpreter is the existing repository-external virtualenv
used by the earlier checkpoints (Python 3.12.3, pytest 8.4.2), invoked as
`python -m pytest <targets> -q -rf`, with no dependency installation.

- Baselines on the frozen pre-change source (exit 0): `baseline-1-proposal-training.txt` 39 passed;
  `baseline-2-direct-resume.txt` 5 passed / 67 deselected; `baseline-3-proposal-research.txt`
  31 passed; `baseline-4-accounts-checkpoint.txt` 1 passed / 56 deselected.
- Focused runs on the final source (exit 0): `focused-6-resume-new.txt` 17 passed;
  `focused-7-module-proposal-training.txt` 57 passed; `focused-8-direct-resume.txt` 5 passed;
  `focused-9-proposal-research.txt` 31 passed; `focused-10-accounts.txt` 1 passed;
  `focused-11-tailscale.txt` 1 passed; `focused-13-new-cases.txt` 2 passed;
  `focused-14-module-proposal-training.txt` 59 passed; `focused-15-direct-resume.txt` 5 passed;
  `focused-16-module-proposal-training.txt` 60 passed.
- Full standard suite `python -m pytest agent_platform/tests`, run twice for two different frozen
  sources: `full-platform-suite.txt` **573 passed, 4 skipped, 1 warning in 496.14 s** against the
  pre-follow-up source, and `full-platform-suite-2.txt` **576 passed, 4 skipped, 1 warning in
  502.40 s** against the final source, both `actual_os_exit_code=0`, `timed_out=False`, 900 s
  deadline.
- The four skipped tests are environment-gated and remain **unpassed**: POSIX attempt process-group
  containment (this host uses the Windows Job Object path), the optional exact-pinned W&B SDK contract,
  and two symlink-refusal tests that need a symlink privilege this Windows host does not hold. They
  were identified once by the earlier published `skip-identification.txt` run, not by a new suite run,
  and the platform-suite receipts themselves record only the count.
- Intermediate failing receipts (`focused-1` through `focused-5`, and `focused-12`) are preserved
  unchanged as the honest
  history of the fixes; they are not evidence of the final state.

### Published slice identity

This checkpoint changes exactly ten files: `application/run_execution_service.py`, `apps/api/main.py`,
`apps/api/schemas.py`, `execution/bundle.py`, `execution/runner.py`,
`infrastructure/persistence/bundle_store.py`, `ports/research_outputs.py`, `ports/workbench.py`,
`tests/test_proposal_training_runs.py` and this document. The four blobs changed by the follow-up
(`execution/runner.py`, `infrastructure/persistence/bundle_store.py`,
`tests/test_proposal_training_runs.py`, this document) were verified byte-identical to their
pre-suite sha256 pins before and after the commit, the ETC runner reference stayed
`sha256 4F6EA8D387ABFEB9D5F1C7E2BFED72C25912D23A9220A962D7F5BB3964BADEDF` at 1864 bytes, and the
replay onto the then-current `main` reproduced all ten reviewed Git blobs exactly.
