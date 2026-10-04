# Owner-declared custom Kaggle workload (private CPU)

This documents the adapter increment that lets an owner-declared custom
Training/Processing project recipe run on a private Kaggle CPU kernel with one
embedded, hash-pinned input file and the existing offline wheel dependencies.

It is a first packet, not the finished product. Mounted competition/dataset
sources and free GPU accelerators are **not** implemented here, and the owner
proposal/approval surface, CLI and GUI belong to the integration work that
follows. The G1 private synthetic smoke gate is unchanged: same policy file,
same reservation directory, same spent counter, same refusal to widen itself.

## Two independent documents

| Purpose | Document | Reservations | Cap |
| --- | --- | --- | --- |
| G1 private synthetic CPU smoke | `kaggle-smoke-policy.json` | `kaggle-smoke-reservations/` | `max_runs` |
| Owner-declared custom CPU run | `kaggle-custom-policy.json` | `kaggle-custom-reservations/` | `max_runs` |

Both live in the runtime directory. Neither policy can spend the other's
allowance, `kaggle-custom-policy.json` defaults to off and is written with
`enabled: false, launch_authorized: false`, and it is only ever created by an
explicit owner action. The custom document is one exact key set
(`custom_policy_is_valid`): private `true`, accelerator `CPU`, data scope
`embedded-pinned-file`, an allow-list of 1-16 `project.<identifier>` recipes,
empty `allowed_competitions`/`allowed_datasets`, and bounded sizes.

## Adapter API (`agent_platform.infrastructure.kaggle_gate`)

```python
custom_status(account_ref=None) -> dict
configure_custom(account_ref, username, *, allowed_recipes, target_python=None,
                 enable=False, launch_authorized=False, max_runs=1,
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
  recipe outside the allow-list, a probe/other runtime pin, a non-CPU device, a
  runtime or output bound or package size over the policy, a missing or changed
  preflight, a `synthetic_data` mismatch, a changed module contract digest, a
  changed owner template, changed pinned input bytes, malformed or moved wheel
  declarations, a path outside `agent_platform/data`, more than one input file,
  a resume/parent attempt, or a result schema that disagrees with the pinned
  evaluation contract.
* `authorize_custom` requires the exact policy digest the attempt was approved
  under. A document edited afterwards refuses the queued attempt instead of
  retargeting it.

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

## Known gap to decide later (reported, not changed here)

`agent_platform/infrastructure/persistence/backup.py` archives the exact smoke
state only (`_KAGGLE_STATE_FILES`, `_KAGGLE_RESERVATIONS`, `_KAGGLE_PACKAGES`).
`kaggle-custom-policy.json` and `kaggle-custom-reservations/` are therefore
neither archived nor refused: a restore would silently return the custom
allowance to unused. Extending that allow-list, and deciding whether a restore
must disable the custom document the way `_disable_staged_policy` disables the
smoke one, is a separate change with its own review - the custom document is
deliberately not absorbed into the G1 staged-policy rewrite.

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
