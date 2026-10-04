# Declared local Python project workloads

This describes the contract for running **your own** Python module as an owned local CPU
run. No new recipe registry entry is needed: an unknown recipe identifier plus a declared
`workload_module` is accepted, with the identity, data and artifact guards in force.

## 1. What the owner declares

Workspace config - `PUT /v1/workspaces/{workspace_id}/config` with `baseline`, `data` and
`evaluation`, e.g. `{"baseline": {}, "data": {"path":
"agent_platform/data/project_template_sample.csv"}, "evaluation": {}}`. `data.path` resolves
against the project root and must be a real file under `agent_platform/data/`; its sha256 is
pinned into the run intent (`apps/api/main.py:658-663`), and a processing task needs no
`evaluation`.

Experiment - `POST /v1/workspaces/{workspace_id}/experiments` (plus `name`, `objective`,
`code_ref`):

```json
{"config": {"recipe": "project.sample_csv", "workload_module": "agent_platform/workloads/project_template.py",
            "task_subtype": "Processing", "preflight": true,
            "run_config": {"task_subtype": "Processing", "column": "value", "transform": "normalize"},
            "result_schema": {"kind": "etc-task-output", "task_subtype": "Processing", "metrics_allowed": false,
                              "required_artifact_kinds": ["dataset", "summary", "report"],
                              "required_payload_fields": ["rows", "synthetic", "column", "transform"],
                              "required_payload_types": {"rows": "integer", "synthetic": "boolean", "column": "string", "transform": "string"}}}}
```

`recipe` is a short owner-declared identifier and `workload_module` an existing `.py` file
under `agent_platform/workloads/` (`apps/api/main.py:600-626`); helpers go in
`config.source_files` (same directory, hashed per file) and third-party code in
`config.dependencies` as `{"name","version","wheel_path"}` wheels under
`agent_platform/wheelhouse/` (`:642-657`).

Start it with `POST .../experiments/{experiment_id}/runs` and
`{"provider": "local", "task_subtype": "Processing", "preflight": true}`. `task_subtype` is
one of `Training`, `EDA`, `Processing`, `Testing`, `Other`; only `Training` maps to
`notebook_type=TRAINING`, and with an unknown recipe the type follows your declared subtype
(`:609-617`).

## 2. CLI

Workflow: `resource set data --file data.json` (or `resource show data`),
`experiment create --file spec.json`, `run start <experiment_id> --provider local
--task-subtype Processing`, then `run show|artifacts|artifact`, all under
`ailab --json --project <root> --api <origin> --workspace <id>`. `resource set|show` wrap the
existing config endpoints for `baseline`, `data` and `evaluation` only (one `GET`, then `PUT`
of all three sections); `experiment create` posts your file as the single JSON object the API
already accepts. Both refuse a missing, unreadable, malformed or non-object file before any
HTTP call.

## 3. Module contract

Your module is the only editable part of the run: the four notebook cells (`CONFIG`,
`INSTALL`, `RUN`, `RESULT`), `run_bundle.py`, the runner, the supervisor and the manifest
are protected and hash-verified, so editing them fails bundle verification.

`preflight(context)` returns `{"passed": true, "scope": {...}}`; `run(context)` returns
`{"measurements": {}, "payload": {...}, "artifacts": [{"kind": "dataset", "path": "..."}, ...]}`.

`context` keys (`execution/runner.py:112-117`): config, input_dir, output_dir, run_id,
source_sha256, data_sha256, inputs, task_subtype, result_schema, evaluation_sha256,
compatibility_sha256, environment, resume_state. Write every artifact inside
`context["output_dir"]`; the runner hashes each one and refuses a missing or altered file.

* Preflight runs in a disposable copy of the bundle inputs with its own output directory
  (`execution/runner.py:195-203`); anything other than `passed is True` aborts the main
  workload before it starts, and the runner writes `preflight.json` itself.
* The runner always adds the pinned `notebook`, `source`, `config`, `manifest` and
  `report` artifacts, then requires your `result_schema["required_artifact_kinds"]`.
* A `Processing`/`EDA`/`Testing`/`Other` task must return empty `measurements`: no metric
  is registered and none may be invented (`execution/runner.py:326`); `payload` must
  satisfy the declared `required_payload_fields`/`required_payload_types` (`:350-365`).
* `Training` instead needs a workspace `evaluation` with a registered metric (`metric`,
  `metrics`, `version`, `direction`, `dataset`, `split`, `scope`, `seed`,
  `synthetic_data_policy`), and `measurements` may contain only those metric names.

## 4. Dependencies, resume, and what stays gated

Declared wheels install **offline** into a per-run virtual environment: `pip install
--no-index --find-links <bundle>/wheelhouse --only-binary=:all: --require-hashes`
(`execution/runner.py:53-80`). With no declared wheels the coordinating interpreter runs the
bundle; nothing is downloaded at run time.

A checkpoint is **not** a generic guarantee. `checkpoint_validation:
"structured-record-v1"` is opt-in and structural only: state hash plus the pinned
code/data/evaluation/compatibility sha256, a pinned Python runtime and a bounded integer
`step` (`execution/runner.py:137-168`). No optimizer, RNG, scheduler or dataloader state is
validated, so resume is promised only for a workload implementing its own explicit resume
contract - never for arbitrary framework state and never by relabelling bare weights.

`agent_platform/workloads/project_template.py` is a small, editable example, and
`agent_platform/data/project_template_sample.csv` is clearly sample test data; a real run
needs your own declared, hash-pinned file.

Still open, deliberately not implemented here: model or GPU execution, live Kaggle dispatch,
and agent-proposal admission for a custom project module (proposals are admitted only for the
two built-in contracts).
