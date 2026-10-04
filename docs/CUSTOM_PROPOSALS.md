# Custom owner-declared proposal modules

A **custom proposal module** lets the workspace owner declare, in the existing baseline JSON,
that a proposal request should run a project-specific Python module instead of the two built-in
synthetic recipes. The declaration is the only switch: nothing is inferred from request prose,
from coder output, or from a mutable client override.

## Where the contract lives

`baseline.module_contract` inside the workspace baseline configuration, set through the existing
`resource set baseline --file` command or the resource JSON in the GUI. No new CLI flag, API
field, table or registry was added.

* **Absent** — behaviour is byte-for-byte the built-in behaviour (`etc.processing_csv`,
  `training.linear_synthetic`), including the existing built-in resume path.
* **Present but `{}`, incomplete, or invalid** — the request is durably parked as
  `WAITING_USER` with the exact `missing_items` findings and a contract-specific
  `required_action`. No agent runtime call, bundle, run or job is created.
* **Present and valid** — custom mode. The contract kind must match the requested task kind.

## Contract shape (version 1)

```json
{
  "version": 1,
  "recipe": "project.custom_csv",
  "task_kind": "Processing",
  "template": {"path": "agent_platform/workloads/project_template.py", "sha256": "<64 hex>"},
  "editable_files": ["workload.py", "source/features.py"],
  "max_file_bytes": 262144,
  "max_total_bytes": 1048576,
  "run_config": {"column": "custom_value", "transform": "normalize", "synthetic_data": true, "preflight_rows": 3},
  "preflight": {"enabled": true, "scope": "first three pinned rows", "rows": 3},
  "result_schema": {"kind": "etc-task-output", "task_subtype": "Processing", "metrics_allowed": false,
                    "required_artifact_kinds": ["dataset", "summary", "report"],
                    "required_payload_fields": ["rows", "synthetic", "column", "transform"],
                    "required_payload_types": {"rows": "integer", "synthetic": "boolean",
                                               "column": "string", "transform": "string"}},
  "dependencies": []
}
```

Rules enforced before anything is created:

* unknown keys are rejected; every key above is required;
* `editable_files` is at most 6 files, always includes the mandatory flat `workload.py`, and any
  extra file must be a flat `source/<identifier>.py` module importable from the bundle;
* `max_file_bytes` / `max_total_bytes` never exceed the existing global bounds (`5000000`);
* `preflight.enabled` must be `true`; `run_config.synthetic_data` is an owner-declared boolean;
* the contract is normalized to `contract_sha256` and pinned into the request context hash and
  the run spec, so the approved bytes and the executed bytes are provably the same.

## What is executed

The coder is handed the actual hash-verified template bytes and the frozen contract. The template
is read from the managed `agent_platform/workloads` tree of the imported checkout (bound at
adapter construction; independent of the storage catalog/datasets root, and injectable only for
isolated containment tests). A template that cannot be read, or whose bytes do not match the
pinned `template.sha256`, parks the request in `WAITING_USER` before the planner runs — it never
falls back to another filesystem location.

A declared helper (`source/features.py`) is persisted by the coder under the proposal source root
(`<request>/source/source/features.py`) and rendered into the bundle exactly once at
`<bundle>/source/features.py`, so the module's `from source.features import ...` import resolves
inside the bundle. Every helper byte is re-hashed against the approved spec at bundle creation and
again by `load_verified`. The bundle then contains `workload.py` plus every declared helper,
reusing the existing global resource bounds, decoding, compile, approval and offline wheelhouse
paths unchanged.

## Refusals that stay refusals

* custom Training without a real pinned CSV (path, hash and version) is refused;
* custom Training must use a registered finite evaluation with its truthful scope; the metric is
  read only from the real run envelope — never from agent text;
* custom Processing stays `outputs_only`: no score, no comparability;
* a missing, non-finite or mismatched metric discovered after launch leaves the attempt
  `measured: false`; it is never converted into a score;
* custom proposals cannot be resumed in this MVP (refused before any process starts); the
  built-in resume path is unchanged;
* the provider/account identity of a launched attempt is pinned by the run itself and is never
  replaced by a client field;
* hashes prove the recorded bytes, not Python correctness and not model quality.

## Fixture limits

`agent_platform/tests/test_proposal_custom_module.py` drives the real local queue, bundle and CPU
runner on a pinned three-row CSV, using a persisted fixture request record. The fixture planner,
coder and analyst are **not** native-model evidence; no provider, vendor, GPU or paid call is
made anywhere in these flows.
