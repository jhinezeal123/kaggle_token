# Custom owner-declared proposal modules

A **custom proposal module** lets the workspace owner declare, in the existing baseline JSON, that a
proposal request runs a project-specific Python module instead of the two built-in synthetic recipes.
The declaration is the only switch: nothing is inferred from request prose, coder output or a client override.

## Where the contract lives

`baseline.module_contract` inside the workspace baseline configuration, set through the existing
`resource set baseline --file` command or the resource JSON in the GUI. No new CLI flag, API
field, table or registry was added.

* **Absent** — the built-in recipes (`etc.processing_csv`, `training.linear_synthetic`) and their
  resume path are unchanged. Records now additionally carry explicit null `module_contract`
  fields, so they are not literally byte-identical to older records even though the executed
  recipe, pins and guards are the same.
* **Present but `{}`, incomplete, or invalid** — the request is durably parked as `WAITING_USER`
  with the exact `missing_items` findings and a contract-specific `required_action`. No agent
  runtime call, bundle, run or job is created.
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

* unknown keys, unknown nested keys and `"version": true` are rejected; `version` must be exactly
  the integer `1`, and every key above is required;
* `editable_files` is at most 6 files, always includes the mandatory flat `workload.py`, and any
  extra file must match the reader's own grammar exactly: a flat ASCII `source/<identifier>.py`
  name of 1..64 characters. Globs, traversal, sub-directories, non-`.py` suffixes, non-ASCII or
  over-long names and duplicates are refused, so a declaration the port accepts is always one the
  adapter can read;
* `template.path` is exactly one flat ASCII `agent_platform/workloads/<name>.py` file;
* `max_file_bytes` / `max_total_bytes` never exceed the existing global bounds (`5000000`);
* `preflight.enabled` must be `true`; `run_config.synthetic_data` is an owner-declared boolean,
  and a `run_config` key naming a provider, endpoint, credential, accelerator or remote target is
  refused, so a contract cannot smuggle a remote call into a local CPU bundle;
* `dependencies` are at most 8 hash-pinned project-local wheels
  (`agent_platform/wheelhouse/<name>.whl`); a provider, URL or index field is refused;
* the only declared structural checkpoint validator is the existing execution-layer spelling
  `structured-record-v1`; requesting it requires both the `checkpoint` and the `report` artifacts
  in the normalized execution spec;
* the contract is normalized and digested into `contract_sha256`. That digest covers **every
  declared owner byte except itself**; proposal source, helper bytes, dataset bytes, evaluation
  scope and diff keep their own existing frozen pins in the request context hash
  (`context_sha256`), so the digest is the owner-contract identity, not a substitute for the
  other pins.

## What is executed

The coder is handed the actual hash-verified template bytes and the frozen contract, read from the`n`agent_platform/workloads` tree of the imported checkout (bound at
adapter construction; independent of the catalog/datasets root, the CWD, and client or environment
paths, and injectable only for isolated containment tests). A template that cannot be read, or
whose bytes do not match the pinned `template.sha256`, parks the request in `WAITING_USER` before
the planner runs — it never falls back to another filesystem location.

A declared helper (`source/features.py`) is rendered into the bundle exactly once at`n`<bundle>/source/features.py`, so its `from source.features import ...` import resolves inside the`nbundle; every helper byte is re-hashed against the approved spec at bundle creation and again by`n`load_verified`. The bundle reuses the existing resource bounds, decoding, compile, approval and`noffline wheelhouse paths unchanged, and a declared pinned wheel is installed offline by the existing`n`pip --no-index` path.

## Owner drift is a refusal, never a re-pin

Approving or launching re-checks the approved intent against the live workspace before any run, job
or child exists: the saved contract is re-digested and must equal the frozen request and run-spec
digests; the live baseline contract is re-validated and must digest the same; the declared template
is re-read through the same port and re-hashed; and the data declaration and evaluation scope are
compared over the union of both declared snapshots, so a removed key, an added key, a 
ull and a
changed type are all drift. Restoring the approved object verbatim is not drift.

## Refusals that stay refusals

* custom Training without a real pinned CSV (path, hash and version) is refused;
* custom Training must use a registered finite evaluation with its truthful scope; the metric is
  read only from the real run envelope — never from agent text, and a real computed `0.0` is a
  valid measurement;
* custom Processing stays `outputs_only`: it has no registered metric, so the existing
  `compare_runs` answers "ETC outputs have no registered metric for score comparison";
* custom Training keeps the existing comparison semantics unchanged: two runs with the same
  pinned data, evaluation, split and scope but different owner code or config are compared by the
  existing pure `compare_runs` and can return the existing comparable verdict, with
  `source_changed` / `config_changed` / `helpers_changed` recording what differed. Neither value
  is an official competition score, and the reference operand goes through the same verifier as the
  primary one, so a mutated contract digest, metric or collection proof on **either** side
  prevents a verdict;
* a missing required artifact, or a malformed, non-finite, out-of-range or mismatching metric
  discovered after launch, leaves the attempt `measured: false`; it is never converted into a
  score;
* custom proposals cannot be resumed in this MVP: the existing resume guard refuses any contract
  other than the bounded synthetic local CPU training contract before a run is created, and the
  bundle layer refuses a custom resume too; a custom checkpoint therefore cannot be promoted or
  resumed here, and requesting structural checkpoint validation only makes the `checkpoint` and
  `report` artifacts required;
* the provider/account identity of a launched attempt is pinned by the run itself and is never
  replaced by a client field;
* hashes prove the recorded bytes, not Python correctness and not model quality.

## Fixture limits

The suite drives the real API, catalog, service, queue, bundle, offline wheel install and CPU
runner on a pinned three-row CSV with a deterministic offline fixture planner, coder and analyst;
every byte a case writes lives under its own temporary root, and this is **not** native-model
evidence.
