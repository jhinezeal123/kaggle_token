# Owner-declared custom Kaggle workload (private CPU or GPU)

This documents the adapter increment that lets an owner-declared custom
Training/Processing project recipe run on a private Kaggle kernel with one
embedded, hash-pinned input file and the existing offline wheel dependencies,
on CPU or on a free GPU when the owner asks for one and the pin agrees.

It is a first packet, not the finished product. Mounted competition/dataset
sources are **not** implemented here, custom resume and checkpoints are refused,
and the owner proposal/approval surface, CLI and GUI belong to the integration
work that follows. The GPU path is implemented and proven by metadata, unit and
fail-closed CPU tests only: no live GPU attempt has been run. The G1 private
synthetic smoke gate is unchanged: same policy file, same reservation directory,
same spent counter, same refusal to widen itself.

## Two independent documents

| Purpose | Document | Reservations | Cap |
| --- | --- | --- | --- |
| G1 private synthetic CPU smoke | `kaggle-smoke-policy.json` | `kaggle-smoke-reservations/` | `max_runs` |
| Owner-declared custom CPU/GPU run | `kaggle-custom-policy.json` | `kaggle-custom-reservations/` | `max_runs` |

Both live in the runtime directory. Neither policy can spend the other's
allowance, `kaggle-custom-policy.json` defaults to off and is written with
`enabled: false, launch_authorized: false`, and it is only ever created by an
explicit owner action. The custom document is one exact key set
(`custom_policy_is_valid`): private `true`, accelerator `CPU` (default) or `GPU`,
data scope `embedded-pinned-file`, an allow-list of 1-16 `project.<identifier>`
recipes, empty `allowed_competitions`/`allowed_datasets`, and bounded sizes.

## Adapter API (`agent_platform.infrastructure.kaggle_gate`)

```python
custom_status(account_ref=None) -> dict   # always carries `bounds`, even with no policy
configure_custom(account_ref, username, *, allowed_recipes, target_python=None,
                 accelerator="CPU", enable=False, launch_authorized=False, max_runs=1,
                 max_runtime_seconds=900, max_package_bytes=1_000_000,
                 max_input_bytes=1_000_000, max_output_bytes=1_000_000) -> dict
custom_context(account_ref, username, manifest, manifest_sha256=None) -> dict | None
authorize_custom(account_ref, username, run_id, package_bytes, manifest,
                 manifest_sha256=None, pinned_policy_sha256=None) -> dict
release_proven_unsent_custom(account_ref, run_id) -> bool
custom_policy_is_valid(value) -> bool          # module level
custom_policy_digest(value) -> str             # module level
```

* `target_python` is never a free choice: it must equal the Python version the
  exact account already proved in its verified runtime profile, and enabling
  requires the recorded verified identity for that exact account.
* `custom_context` returns `None` for any bundle that is not an owner-declared
  module contract, so a built-in recipe or a runtime probe can never be
  authorized by this document.
* Everything else is refused, never re-pinned: another account identity, a
  recipe outside the allow-list, a probe/other runtime pin, a device that does
  not match the authorized accelerator, a
  runtime or output bound or package size over the policy, a missing or changed
  preflight, a `synthetic_data` mismatch, a changed module contract digest, a
  changed owner template, changed pinned input bytes, malformed or moved wheel
  declarations, a path outside `agent_platform/data`, more than one input file,
  a resume/parent attempt, or a result schema that disagrees with the pinned
  evaluation contract.
* `authorize_custom` requires the exact policy digest the attempt was approved
  under. A document edited afterwards refuses the queued attempt instead of
  retargeting it.
* A bundle may freeze that digest as `execution_spec["custom_policy_sha256"]`
  (optional top-level manifest `custom_policy_sha256`, written only when it is a
  valid 64-hex digest). `custom_context` then compares it with the current
  document before anything is permitted: an allowance edited while the attempt
  was queued is refused before the one save. A bundle without the pin is the
  direct/manual path only - the queued approval path always sets it.

## Adapter wiring (`agent_platform.infrastructure.kaggle_notebook_env`)

* `prepare(...)` revalidates the custom contract from the digest-verified
  deployment before any credential or client exists, and pins
  `custom_policy_sha256` into the durable `intent.json`.
* `submit(...)` spends one custom reservation through `authorize_custom` and
  keeps one mutating provider request. A proven-unsent final guard releases the
  custom reservation only.
* The generated notebook, its four protected cells, the embedded archive, the
  private/internet-off/no-accelerator request flags and the provider-side
  timeout (`policy["max_runtime_seconds"]`) are the same shapes the smoke path
  already uses.

## Integration handoff (owner proposal -> policy approval -> CLI/GUI)

1. Save the allowance first, from the verified identity and the proved Python:

   ```python
   gate.configure_custom(account_ref, username, allowed_recipes=["project.<owner_recipe>"],
                         enable=True, launch_authorized=True, max_runs=1,
                         max_runtime_seconds=1800, max_output_bytes=8_000_000)
   ```

   Read back `gate.custom_status(account_ref)` for the pre-launch refusal the way
   the smoke path reads `gate.status(account_ref)`: `ready` (and `enabled`),
   `reason`, `policy_sha256`, `target_python`, `max_runtime_seconds`,
   `max_output_bytes`, `allowed_recipes`, `used_runs`/`remaining_runs`. Asking
   about an account the document does not own reports `ready: false`, so a
   permission is never derived from an accelerator field or a recipe name alone.

2. When the approved run is turned into a remote execution spec, set the three
   provider fields and the custom pins from that same document, exactly as the
   smoke path does from the smoke document:

   ```python
   status = gate.custom_status(account_ref)
   if not status["ready"]:
       raise ValueError("Kaggle launch is unavailable: " + str(status["reason"]))
   execution_spec["target_runtime"] = {"provider": "kaggle", "python": status["target_python"]}
   execution_spec["account_username"] = username    # the verified username, not a request flag
   execution_spec["timeout_seconds"] = int(status["max_runtime_seconds"])
   execution_spec["max_output_bytes"] = min(int(experiment.config.get("max_output_bytes", status["max_output_bytes"])),
                                            status["max_output_bytes"])
   execution_spec["module_contract"] = contract      # the normalized owner contract
   execution_spec["data_path"] = "agent_platform/data/<owner_file>.csv"   # exactly one pinned file
   execution_spec["dependencies"] = [dict(item) for item in contract["dependencies"]]
   ```

   Without a pinned `target_runtime` the bundle reader refuses a remote package
   ("Remote bundles require a pinned target_runtime before packaging"), so a
   custom Kaggle attempt must set it from the same document that authorizes it.

3. Reserve the provider call only after the intent exists: `prepare()` refuses a
   custom bundle while the document is missing, disabled or edited, and
   `submit()` refuses a document whose digest differs from the intent's pin.

## Capabilities and bounds an owner may declare

`gate.custom_status(account_ref)["bounds"]` is the single source for what this gate
accepts, so a client can offer exactly those choices instead of hardcoding them:

| Bound | Value | Why that value |
| --- | --- | --- |
| `max_runs` | 1 000 | an owner budget, spent one reservation per attempt |
| `max_runtime_seconds` | 43 200 (12 h) | sent as the request's `session_timeout_seconds`; the provider still enforces its own ceiling |
| `max_package_bytes` | 22 000 000 | real technical constraint of the private deployment transfer |
| `max_input_bytes` | 20 000 000 | real technical constraint of the single embedded pinned file |
| `max_output_bytes` | 100 000 000 | the collector's own aggregate bound, `min(100_000_000, declared_cap)` |
| `max_artifact_output_bytes` | 100 000 000 | one artifact is streamed in bounded chunks and refused the moment it exceeds its limit |
| `max_result_output_bytes` | 8 000 000 | the result envelope is parsed as JSON in memory, so it keeps its own tighter bound |
| `accelerators` | `["CPU", "GPU"]` | the two the policy, the frozen pin, the runner and the request can agree on |

Every value stays a bounded, explicit owner declaration and the allowance is still off
by default (`enabled` and `launch_authorized` must both be given). G1 smoke keeps its own
separate, much smaller caps, its own reservation counter and its own document.

## Choosing an accelerator

`accelerator` is a policy field with `CPU` (default) or `GPU`, and it is honoured only
where all four layers agree:

1. the policy names the accelerator;
2. the deployment is packaged with `spec["device"]` = `cpu` or `cuda` and the frozen
   `manifest.resource_limits.device` carries it;
3. `custom_context`/`authorize_custom` refuse any mismatch between the two before a
   single provider request is sent;
4. the request sets `enable_gpu` only for a `GPU` allowance (`enable_tpu` stays false,
   the kernel stays private), and the **runner proves the device in the target runtime**:
   a `cuda` pin is refused unless `torch.cuda.is_available()`, so a CPU machine can never
   produce a run stamped as a GPU one.

State of the evidence: this is metadata, unit and fail-closed proof only. A GPU-policy
attempt is asserted to set `enable_gpu: true`, a CUDA-pinned bundle is asserted to be
refused on this CPU machine with no run started (`device: gpu` is refused as an
unsupported device), and the CPU route is unchanged and still green. **No live GPU
attempt has been run and no GPU success is claimed.**

## Not available on this route

* **Mounted competition or dataset input.** The request sends empty source lists and the
  policy requires exactly one embedded, hash-pinned file. A mount must be pinned to exact
  immutable bytes (owner, slug and version) before it can be frozen in the manifest; an
  unversioned slug is not a pin, so nothing is written as a placeholder.
* **Custom resume or checkpoint.** An attempt with `parent_run_id` or `resume_checkpoint`
  is still refused.

## Local backup and restore

The custom allowance is archived state, not free-form data-directory content.
`agent_platform/infrastructure/persistence/backup.py` now covers it in the same
exact-state allow-list as the smoke allowance:

* `kaggle-custom-policy.json` is archived under kind `kaggle_custom_policy` and
  validated with the gate's own `custom_policy_is_valid`; an invalid, unrecognized
  or credential-shaped document is refused before anything is published.
* `kaggle-custom-reservations/` is archived with kind `kaggle_reservation`, and each
  record must keep the gate's filename contract, belong to the directory it sits in
  (`kind: "custom"` only there) and match its account/run identity. Traversal,
  symbolic links, unknown record kinds and unmanifested files are still refused.

A restore preserves the exact custom spend (one spent run restores as one spent run),
the recorded digests and every limit, then clears both launch flags of each restored
document - `enabled` and `launch_authorized` - exactly as it already does for G1, so a
restored directory is never launchable on its own. The smoke allowance keeps its own
separate counter and flag report; an archive written before this change, without any
custom state, still restores with the custom allowance reported as absent and disabled.

## Verification

```powershell
.venv\Scripts\python.exe -m pytest agent_platform/tests/test_kaggle_custom_policy.py `
    agent_platform/tests/test_kaggle_custom_deployment.py -q
.venv\Scripts\python.exe -m pytest agent_platform/tests/test_kaggle_gate_configure.py `
    agent_platform/tests/test_accounts.py agent_platform/tests/test_backup.py -q
```

The first file covers the policy document, the counters and every refusal; the
second drives the real adapter with a local fixture client and then runs the
generated four protected cells from an extracted deployment copy, so the pinned
CSV is processed by the same archive and runner the remote kernel would use. No
test contacts the vendor, and every account fixture is an obviously fake
`KGAT_fixture...` value.

## Plan receipt (integration, 2026-10-04)

* Proven leaf: only the focused nodes actually executed in this integration worktree - the
  cross-author Processing approval through a real temporary database and two Tailscale
  actors, the queued-attempt policy-pin refusal, the bounds on every custom status path,
  replay after a policy edit, the GPU ask with a fail-closed CPU refusal, and the
  architecture node. No fake-fixture "full integration" claim is made.
* Open and unproved: M3, M4 and M5 macro goals remain open; the native current-AI budget is
  unspent and unproved; no live GPU attempt has been made; mounted competition/dataset
  input, custom resume/checkpoint and a terminal cancel proof are absent, so the cancel
  acknowledgement stays active; the physical second device is unproved.
* No vendor or model calls were made for this packet, and no Save, reservation or live
  cancel mutation was performed.
