"""Local, one-attempt policy gate for the first private Kaggle smoke.

The gate contains no credential. Its file and one-use reservation live under
the ignored runtime directory; the credential remains in the existing
account-specific token file.

Two separate documents share this one gate, each with its own purpose, its own
allowance and its own reservation counter:

* ``kaggle-smoke-policy.json`` + ``kaggle-smoke-reservations/``: the G1 private
  synthetic CPU smoke, unchanged;
* ``kaggle-custom-policy.json`` + ``kaggle-custom-reservations/``: an explicit
  owner allowance for owner-declared ``project.*`` module contracts with one
  pinned real input file and offline wheels, private CPU only. It is saved
  disabled, so an unconfigured machine can never infer a custom launch.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_platform.ports.research_outputs import module_contract_sha256


def safe_identity(value: Any) -> bool:
    """Exact shape of a local account or workspace identity recorded in the runtime directory."""
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value)) and "KGAT_" not in value


def policy_is_valid(value: Any) -> bool:
    """Structure of a local G1 Kaggle smoke policy; shared with the offline backup validator."""
    return (isinstance(value, dict) and value.get("version") == 1
            and type(value.get("enabled")) is bool and type(value.get("launch_authorized")) is bool
            and safe_identity(value.get("account_ref"))
            and safe_identity(value.get("username")) and value.get("private") is True
            and (value.get("target_python") is None or isinstance(value.get("target_python"),str)
                 and (re.fullmatch(r"\d{1,2}\.\d{1,2}(?:\.\d{1,3})?",value["target_python"])
                      or value["target_python"]=="discover"))
            and value.get("accelerator") == "CPU" and value.get("data_scope") == "synthetic-only"
            and type(value.get("max_runs")) is int and 1 <= value["max_runs"] <= 3
            and type(value.get("max_runtime_seconds")) is int
            and 60 <= value["max_runtime_seconds"] <= 900 and type(value.get("max_package_bytes")) is int
            and 1024 <= value["max_package_bytes"] <= 1_000_000
            and (value.get("target_python")!="discover" or (value.get("max_runs") in {1,3}
                and value.get("max_runtime_seconds")==60 and value.get("max_package_bytes")==1_000_000))
            and value.get("allowed_competitions") == [] and value.get("allowed_datasets") == [])


CUSTOM_POLICY_NAME = "kaggle-custom-policy.json"
CUSTOM_RESERVATIONS_NAME = "kaggle-custom-reservations"
CUSTOM_POLICY_VERSION = 1
# The custom allowance keeps the two limits that are real technical constraints of the
# private transfer (the 22 MB compressed deployment and the single embedded input file),
# and otherwise lets an owner declare a budget that can carry real training: many attempts,
# up to the provider's own session length, and an output aggregate the collector can
# actually fetch. The provider still enforces its own ceiling on the request; these are the
# values the local gate refuses to exceed, and they are reported so a client can offer the
# same choices. G1 smoke keeps its own, much smaller, separate caps.
CUSTOM_MAX_PACKAGE_BYTES = 22_000_000
CUSTOM_MAX_INPUT_BYTES = 20_000_000
# The collector's aggregate bound (`min(100_000_000, declared_cap)`) is what actually ships.
CUSTOM_MAX_OUTPUT_BYTES = 100_000_000
CUSTOM_MAX_RUNTIME_SECONDS = 43_200
CUSTOM_MAX_RUNS = 1_000
# One artifact is streamed in bounded chunks and refused the moment it exceeds its own
# limit, so a checkpoint may use the whole aggregate; only the small result envelope keeps
# its own tighter bound because it is parsed as JSON in memory.
CUSTOM_MAX_ARTIFACT_BYTES = 100_000_000
CUSTOM_MAX_RESULT_BYTES = 8_000_000
# The accelerators this route can describe end to end: the frozen manifest carries the
# device, the runner proves it in the target runtime, and the request asks the provider
# for exactly that. CPU stays the default, and G1 keeps its own CPU-only path.
CUSTOM_ACCELERATORS = ("CPU", "GPU")
_CUSTOM_DEVICE = {"CPU": "cpu", "GPU": "cuda"}
CUSTOM_POLICY_KEYS = (
    "version", "enabled", "launch_authorized", "account_ref", "username", "private",
    "accelerator", "data_scope", "target_python", "allowed_recipes", "max_runs",
    "max_runtime_seconds", "max_package_bytes", "max_input_bytes", "max_output_bytes",
    "allowed_competitions", "allowed_datasets",
)
_CUSTOM_RECIPE = re.compile(r"project\.[a-z][a-z0-9_]{0,47}\Z")
_CUSTOM_DIGEST = re.compile(r"[a-f0-9]{64}\Z")


def custom_bounds() -> dict[str, Any]:
    """Every ceiling this route enforces, so a client offers exactly these choices.

    The same literal answer is returned on every status path - including an absent,
    unreadable or invalid document, and a wrong account - because a configure form needs
    the choices before any policy exists. A bound says nothing about readiness: `ready`
    stays false until the exact identity, runtime profile and policy all agree.
    """
    return {"max_runs":CUSTOM_MAX_RUNS,"max_runtime_seconds":CUSTOM_MAX_RUNTIME_SECONDS,
            "max_package_bytes":CUSTOM_MAX_PACKAGE_BYTES,"max_input_bytes":CUSTOM_MAX_INPUT_BYTES,
            "max_output_bytes":CUSTOM_MAX_OUTPUT_BYTES,
            "max_artifact_output_bytes":CUSTOM_MAX_ARTIFACT_BYTES,
            "max_result_output_bytes":CUSTOM_MAX_RESULT_BYTES,
            "accelerators":list(CUSTOM_ACCELERATORS)}


def custom_policy_is_valid(value: Any) -> bool:
    """Structure of the owner-declared custom Kaggle CPU policy.

    One purpose, one exact key set: an unknown field is a refusal rather than a
    silently carried option. The policy can only ever describe a private CPU
    attempt on exactly one account, with one pinned local input file and no
    competition or dataset mount.
    """
    if not isinstance(value, dict) or set(value) != set(CUSTOM_POLICY_KEYS):
        return False
    if value.get("version") != CUSTOM_POLICY_VERSION:
        return False
    if type(value.get("enabled")) is not bool or type(value.get("launch_authorized")) is not bool:
        return False
    if not safe_identity(value.get("account_ref")) or not safe_identity(value.get("username")):
        return False
    if value.get("private") is not True or value.get("accelerator") not in CUSTOM_ACCELERATORS:
        return False
    if value.get("data_scope") != "embedded-pinned-file":
        return False
    if not isinstance(value.get("target_python"), str) or not re.fullmatch(
            r"\d{1,2}\.\d{1,2}(?:\.\d{1,3})?", value["target_python"]):
        return False
    recipes = value.get("allowed_recipes")
    if (not isinstance(recipes, list) or not 1 <= len(recipes) <= 16
            or any(not isinstance(item, str) or _CUSTOM_RECIPE.fullmatch(item) is None for item in recipes)
            or len(set(recipes)) != len(recipes)):
        return False
    bounds = ((value.get("max_runs"), 1, CUSTOM_MAX_RUNS),
              (value.get("max_runtime_seconds"), 60, CUSTOM_MAX_RUNTIME_SECONDS),
              (value.get("max_package_bytes"), 1_024, CUSTOM_MAX_PACKAGE_BYTES),
              (value.get("max_input_bytes"), 1, CUSTOM_MAX_INPUT_BYTES),
              (value.get("max_output_bytes"), 4_096, CUSTOM_MAX_OUTPUT_BYTES))
    if any(type(item) is not int or not low <= item <= high for item, low, high in bounds):
        return False
    return value.get("allowed_competitions") == [] and value.get("allowed_datasets") == []


def custom_policy_digest(value: dict[str, Any]) -> str:
    """Canonical digest of the exact validated policy bytes carried by an intent."""
    import hashlib
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode("utf-8")).hexdigest()


def _custom_manifest(manifest: Any) -> bool:
    """An owner-declared module contract is required; a recipe name alone is never permission."""
    if not isinstance(manifest, dict):
        return False
    contract = manifest.get("module_contract")
    recipe = manifest.get("recipe")
    return (isinstance(contract, dict) and isinstance(recipe, str)
            and _CUSTOM_RECIPE.fullmatch(recipe) is not None
            and contract.get("recipe") == recipe)


class KaggleLaunchGate:
    def __init__(self, runtime_dir: Path, project_root: Path, account_root: Path | None = None) -> None:
        self.runtime_dir = runtime_dir.resolve()
        self.project_root = project_root.resolve()
        # Source bundles stay under the project root. The registry and the
        # account credential files may be configured to a separate owner
        # directory; resolving here also canonicalizes any reparse point so the
        # containment checks below compare against the real target.
        self.account_root = Path(account_root).resolve() if account_root else self.project_root
        self.path = self.runtime_dir / "kaggle-smoke-policy.json"
        self.reservations = self.runtime_dir / "kaggle-smoke-reservations"
        # The custom allowance is a second, explicitly enabled document with its own
        # reservation directory, so neither policy can spend the other's allowance.
        self.custom_path = self.runtime_dir / CUSTOM_POLICY_NAME
        self.custom_reservations = self.runtime_dir / CUSTOM_RESERVATIONS_NAME

    def status(self, account_ref: str | None = None) -> dict[str, Any]:
        try:
            policy = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"configured":False,"enabled": False, "ready": False, "reason": "No local smoke policy is configured"}
        except (OSError, ValueError):
            return {"configured":False,"enabled": False, "ready": False, "reason": "Local smoke policy is unreadable or malformed"}
        valid = self._valid(policy)
        if not isinstance(policy, dict):
            return {"configured":False,"enabled": False, "ready": False, "reason": "Local smoke policy has an invalid structure"}
        if not valid:
            return {"configured":False,"enabled":False,"ready":False,"reason":"Local smoke policy is disabled or invalid"}
        selected = account_ref or policy.get("account_ref")
        used = self._used(selected) if valid and selected else 0
        reserved = used >= policy.get("max_runs", 1)
        verified=self._identity_record(policy.get("account_ref"),policy.get("username")) if valid else False
        probe_pending=bool(valid and policy.get("target_python")=="discover" and used==0)
        runtime_pinned=bool(valid and isinstance(policy.get("target_python"),str) and policy.get("target_python")!="discover"
            and self._runtime_profile_matches(policy))
        runtime_ready=runtime_pinned or probe_pending
        return {"configured":True,"enabled": bool(valid and policy["enabled"] and policy["launch_authorized"] and verified and runtime_ready), "ready": bool(valid and policy["enabled"] and policy["launch_authorized"] and verified and runtime_ready and not reserved),
                "reason": ("Configured smoke run allowance is used" if reserved else
                           "Exact token identity needs a fresh local verification" if not verified else
                           "Policy saved; remote launch is awaiting separate G1-B authorization" if not policy["launch_authorized"] else
                           "Policy is disabled" if not policy["enabled"] else
                           "One private CPU runtime diagnostic is authorized; its exact output must be collected before other runs" if probe_pending else
                           "The authorized runtime diagnostic is unresolved; do not retry or create another probe" if valid and policy.get("target_python")=="discover" else
                           "Target Kaggle Python must be pinned from a verified runtime diagnostic" if not runtime_pinned else
                           "Policy allows bounded private CPU synthetic smoke"),
                "account_ref": policy.get("account_ref") if valid else None,"identity_verified":verified,
                "max_runs": policy.get("max_runs") if valid else None, "used_runs": used if valid else None,
                "remaining_runs": max(0,policy.get("max_runs",0)-used) if valid else None,
                "max_runtime_seconds": policy.get("max_runtime_seconds") if valid else None,
                "max_package_bytes": policy.get("max_package_bytes") if valid else None,
                "target_python": policy.get("target_python") if valid else None,
                "accelerator": "CPU" if valid else None, "private": True if valid else None,
                "data_scope": "synthetic only" if valid else None}

    def configure(self, account_ref: str, username: str, *, enable: bool = False,
                  launch_authorized: bool = False, max_runs: int = 2,
                  max_runtime_seconds: int = 900, max_package_bytes: int = 1_000_000,
                  target_python: str | None = None) -> dict[str, Any]:
        if not self._safe_identity(account_ref) or not self._safe_identity(username):
            raise ValueError("Account reference and username must be non-secret identifiers")
        if enable != launch_authorized:
            raise ValueError("Enabling Kaggle launch requires both explicit enable and launch-authorization flags")
        if type(max_runtime_seconds) is not int or not 60 <= max_runtime_seconds <= 900:
            raise ValueError("Smoke runtime must be from 60 to 900 seconds")
        if type(max_runs) is not int or not 1 <= max_runs <= 3:
            raise ValueError("Smoke run count must be from 1 to 3")
        if type(max_package_bytes) is not int or not 1_024 <= max_package_bytes <= 1_000_000:
            raise ValueError("Smoke package size must be from 1 KB to 1 MB")
        if target_python is not None and (not isinstance(target_python,str)
                or not (re.fullmatch(r"\d{1,2}\.\d{1,2}(?:\.\d{1,3})?",target_python) or target_python=="discover")):
            raise ValueError("Target Kaggle Python must be an explicit version or the one-time runtime diagnostic mode")
        if target_python=="discover" and (max_runs not in {1,3} or max_runtime_seconds!=60 or max_package_bytes!=1_000_000):
            raise ValueError("Runtime discovery policy uses a 60-second and 1 MB package bound, with one probe-only run or a separately reviewed three-run lifecycle allowance")
        if (enable or launch_authorized) and target_python is None:
            raise RuntimeError("Pin a verified Kaggle Python version or explicitly authorize the one-time runtime diagnostic")
        if (enable or launch_authorized) and not self._identity_record(account_ref,username):
            raise RuntimeError("Run `ailab kaggle verify <account-ref>` and confirm the exact owner identity before enabling G1")
        value = {"version": 1, "enabled": bool(enable), "account_ref": account_ref,
                 "launch_authorized":bool(launch_authorized),
                 "username": username, "private": True, "accelerator": "CPU",
                 "target_python":target_python,
                 "data_scope": "synthetic-only", "max_runs": max_runs,
                 "max_runtime_seconds": max_runtime_seconds, "max_package_bytes": max_package_bytes,
                 "allowed_competitions": [], "allowed_datasets": []}
        reusable = self._reusable_runtime_pins(account_ref, username, target_python)
        if reusable: value.update(reusable)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(value, sort_keys=True, indent=2), encoding="utf-8")
        os.replace(temporary, self.path)
        try: os.chmod(self.path, 0o600)
        except OSError: pass
        return self.status(account_ref)

    def record_verified_identity(self, account_ref: str, username: str, api_token: str,
                                 actual_username: str, active: bool) -> dict[str, Any]:
        if (not self._safe_identity(account_ref) or not self._safe_identity(username)
                or not isinstance(api_token,str) or not re.fullmatch(r"KGAT_[A-Za-z0-9_-]{20,512}",api_token)
                or active is not True or actual_username != username):
            raise RuntimeError("The Kaggle token did not verify the registered account identity")
        import hashlib
        record={"account_ref":account_ref,"username":username,
                "credential_sha256":hashlib.sha256(api_token.encode()).hexdigest(),
                "verified_at":__import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()}
        self.runtime_dir.mkdir(parents=True,exist_ok=True)
        path=self.runtime_dir/"kaggle-verified-identity.json"
        temp=path.with_suffix(".tmp")
        temp.write_text(json.dumps(record,sort_keys=True),encoding="utf-8");os.replace(temp,path)
        try:os.chmod(path,0o600)
        except OSError:pass
        return {"verified":True,"account_ref":account_ref,"username":username}

    def identity_verified(self, account_ref: str, username: str) -> bool:
        """Validate saved read-only identity evidence against the current token file."""
        return self._identity_record(account_ref,username)

    def _identity_record(self,account_ref,username):
        if not self._safe_identity(account_ref) or not self._safe_identity(username):return False
        try:record=json.loads((self.runtime_dir/"kaggle-verified-identity.json").read_text(encoding="utf-8"))
        except (OSError,ValueError):return False
        if not isinstance(record,dict):return False
        if record.get("account_ref")!=account_ref or record.get("username")!=username:return False
        try:credential=self.credential(account_ref,username)
        except RuntimeError:return False
        import hashlib
        return record.get("credential_sha256")==hashlib.sha256(credential["api_token"].encode()).hexdigest()

    def _reusable_runtime_pins(self,account_ref,username,target_python):
        """Keep the existing runtime-diagnostic pin only for its own unchanged context.

        The pin names the exact probe that proved the target Python. Re-configuring the
        allowance or the launch flags must not silently unprove it, but no caller may
        supply a pin either: it is read back from the validated policy and carried
        forward only while the observed identity and the saved runtime profile still
        describe the same account, username and target.
        """
        try:candidate=json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError,ValueError):return None
        if not self._valid(candidate):return None
        if (candidate.get("account_ref")!=account_ref or candidate.get("username")!=username
                or candidate.get("target_python")!=target_python):return None
        run_id=candidate.get("runtime_probe_run_id");manifest_sha256=candidate.get("runtime_probe_manifest_sha256")
        if not isinstance(run_id,str) or not isinstance(manifest_sha256,str):return None
        if not self._identity_record(account_ref,username) or not self._runtime_profile_matches(candidate):return None
        return {"runtime_probe_run_id":run_id,"runtime_probe_manifest_sha256":manifest_sha256}

    def authorize(self, account_ref: str, username: str, run_id: str, package_bytes: int,
                  manifest: dict[str, Any], manifest_sha256: str | None = None) -> dict[str, Any]:
        policy = self._read_valid()
        if (not policy["enabled"] or not policy["launch_authorized"] or policy["account_ref"] != account_ref
                or policy["username"] != username or not self._identity_record(account_ref,username)):
            raise RuntimeError("The local G1 policy does not authorize this exact Kaggle account")
        target=manifest.get("target_runtime")
        runtime_probe=(isinstance(target,dict) and target.get("provider")=="kaggle"
            and target.get("python")=="discover" and target.get("mode")=="runtime_probe"
            and manifest.get("recipe")=="training.linear_synthetic")
        if (not isinstance(target,dict) or target.get("provider")!="kaggle"
                or (runtime_probe and policy.get("target_python")!="discover")
                or (not runtime_probe and ("mode" in target or target.get("python")!=policy.get("target_python")
                    or not self._runtime_profile_matches(policy)))):
            raise RuntimeError("Kaggle bundle target runtime differs from the explicitly authorized policy pin")
        if not re.fullmatch(r"run_[a-f0-9]{32}",run_id):
            raise ValueError("Invalid G1 execution attempt identity")
        if type(package_bytes) is not int or package_bytes > policy["max_package_bytes"]:
            raise RuntimeError("Pinned deployment exceeds the G1 smoke package limit")
        inputs = manifest.get("inputs", {})
        evaluation=manifest.get("evaluation",{})
        config=manifest.get("config",{})
        eval_pins={key:evaluation.get(key) for key in ("schema","version","metric","direction","dataset","split","scope")}
        allowed_eval={"schema":"synthetic_mse","version":"1","metric":"mse","direction":"minimize",
                      "dataset":"synthetic","split":"held-out","scope":"one point"}
        source = manifest.get("source", {})
        source_path=source.get("path") if isinstance(source,dict) else None
        source_digest=None
        if source_path=="agent_platform/workloads/training_linear.py":
            try:
                source_file=(self.project_root/source_path).resolve()
                if self.project_root in source_file.parents:
                    source_digest=__import__("hashlib").sha256(source_file.read_bytes()).hexdigest()
            except (OSError,TypeError,ValueError):pass
        if (manifest.get("recipe") not in {"training.linear_synthetic"}
                or source_path!="agent_platform/workloads/training_linear.py"
                or source_digest!=source.get("sha256")
                or manifest.get("notebook_type")!="TRAINING" or manifest.get("task_subtype")!="Training"
                or inputs.get("kind") != "synthetic" or inputs.get("files") != []
                or manifest.get("resource_limits", {}).get("device") != "cpu"
                or type(manifest.get("resource_limits",{}).get("timeout_seconds")) is not int
                or manifest["resource_limits"]["timeout_seconds"] > policy["max_runtime_seconds"]
                or manifest.get("preflight",{}).get("enabled") is not True
                or eval_pins!=allowed_eval
                or not isinstance(evaluation.get("synthetic_data_policy"),str)
                or "synthetic" not in evaluation["synthetic_data_policy"].casefold()
                or not isinstance(config,dict) or set(config)-{"steps","seed","learning_rate","step_delay_seconds"}
                or type(config.get("steps")) is not int or not 1 <= config["steps"] <= 100
                or type(config.get("seed")) is not int or not 0 <= config["seed"] <= 2_147_483_647
                or type(manifest.get("resource_limits",{}).get("max_output_bytes")) is not int
                or manifest["resource_limits"]["max_output_bytes"]>1_000_000
                or (runtime_probe and config["steps"]>20)
                or evaluation.get("seed")!=config["seed"]
                or ("learning_rate" in config and (type(config["learning_rate"]) not in {int,float}
                    or not 0 < config["learning_rate"] <= .1))
                or ("step_delay_seconds" in config and (type(config["step_delay_seconds"]) not in {int,float}
                    or not 0 <= config["step_delay_seconds"] <= .5))
                or manifest.get("dependencies",{}).get("packages")!=[]
                or manifest.get("source_files")!=[]
                or manifest.get("parent_run_id") is not None
                or (runtime_probe and (manifest.get("inputs",{}).get("files")!=[]
                    or config.get("step_delay_seconds",0)!=0 or manifest.get("resume_checkpoint") is not None))):
            raise RuntimeError("G1 permits only the built-in CPU synthetic training smoke")
        self.reservations.mkdir(parents=True, exist_ok=True)
        reservation,lock_path=self._reservation_paths(self.reservations,account_ref,run_id)
        self._acquire_reservation_lock(lock_path,"G1 run allowance is being reserved; retry only after explicit reconciliation")
        is_probe=runtime_probe
        if is_probe and self._used(account_ref)>=1:
            self._release_lock(lock_path)
            raise RuntimeError("The one-time runtime diagnostic is already reserved; reconcile its exact attempt without retry")
        record_value={"account_ref": account_ref, "username": username, "run_id": run_id,
            "policy_version": 1,"kind":"runtime_probe" if is_probe else "smoke",
            "manifest_sha256":manifest_sha256,"source_sha256":source.get("sha256"),
            "kernel_slug":f"{username}/ailab-{run_id[4:]}"}
        try:
            if self._used(account_ref)>=policy["max_runs"]:
                raise RuntimeError("The configured G1 smoke run allowance is consumed; reconcile it before further work")
            self._write_reservation(reservation,record_value)
        finally:
            self._release_lock(lock_path)
        return policy

    def custom_status(self, account_ref: str | None = None) -> dict[str, Any]:
        """Read-only state of the custom workload allowance; it is never a permission by itself."""
        try: policy=json.loads(self.custom_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"configured":False,"enabled":False,"ready":False,"bounds":custom_bounds(),
                    "reason":"No local custom Kaggle workload policy is configured"}
        except (OSError,ValueError):
            return {"configured":False,"enabled":False,"ready":False,"bounds":custom_bounds(),
                    "reason":"The local custom Kaggle policy is unreadable or malformed"}
        if not isinstance(policy,dict):
            return {"configured":False,"enabled":False,"ready":False,"bounds":custom_bounds(),
                    "reason":"The local custom Kaggle policy has an invalid structure"}
        if not custom_policy_is_valid(policy):
            return {"configured":False,"enabled":False,"ready":False,"bounds":custom_bounds(),
                    "reason":"The local custom Kaggle policy is disabled or invalid"}
        selected=account_ref or policy["account_ref"]
        mismatch=selected!=policy["account_ref"]
        used=self._used_in(self.custom_reservations,selected)
        reserved=used>=policy["max_runs"]
        verified=self._identity_record(policy["account_ref"],policy["username"])
        profile=self._verified_runtime_profile(policy["account_ref"],policy["username"])
        runtime_pinned=bool(profile is not None and profile.get("python")==policy["target_python"])
        return {"configured":True,
                "enabled":bool(policy["enabled"] and policy["launch_authorized"] and verified
                               and runtime_pinned and not mismatch),
                "ready":bool(policy["enabled"] and policy["launch_authorized"] and verified
                             and runtime_pinned and not reserved and not mismatch),
                "reason": ("The custom Kaggle policy does not authorize this exact account identity" if mismatch else
                           "Configured custom run allowance is used" if reserved else
                           "Exact token identity needs a fresh local verification" if not verified else
                           "Policy saved; custom remote launch is awaiting separate owner authorization" if not policy["launch_authorized"] else
                           "Policy is disabled" if not policy["enabled"] else
                           "Target Kaggle Python must come from the already verified runtime profile" if not runtime_pinned else
                           f"Policy allows bounded private {policy['accelerator']} owner-declared project runs"),
                "account_ref": policy["account_ref"], "username": policy["username"],
                "identity_verified":verified,"runtime_pinned":runtime_pinned,
                "policy_sha256":custom_policy_digest(policy),"target_python":policy["target_python"],
                "allowed_recipes":list(policy["allowed_recipes"]),"max_runs":policy["max_runs"],
                "used_runs":used,"remaining_runs":max(0,policy["max_runs"]-used),
                "max_runtime_seconds":policy["max_runtime_seconds"],
                "max_package_bytes":policy["max_package_bytes"],
                "max_input_bytes":policy["max_input_bytes"],
                "max_output_bytes":policy["max_output_bytes"],
                "accelerator":policy["accelerator"],"private":True,"data_scope":"one embedded pinned input file",
                # The exact choices a client may offer come from the gate, so a CLI or
                # view never has to hardcode a bound this gate would refuse.
                "bounds":custom_bounds()}

    def configure_custom(self, account_ref: str, username: str, *, allowed_recipes: list[str],
                         target_python: str | None = None, accelerator: str = "CPU",
                         enable: bool = False, launch_authorized: bool = False, max_runs: int = 1,
                         max_runtime_seconds: int = 900, max_package_bytes: int = 1_000_000,
                         max_input_bytes: int = 1_000_000,
                         max_output_bytes: int = 1_000_000) -> dict[str, Any]:
        """Save the explicit custom allowance, disabled unless both owner flags are given.

        The target Python is never a caller's free choice: it is read from the runtime
        profile the exact account already proved, and a caller may only repeat that value.
        """
        if not self._safe_identity(account_ref) or not self._safe_identity(username):
            raise ValueError("Account reference and username must be non-secret identifiers")
        if enable != launch_authorized:
            raise ValueError("Enabling a custom Kaggle allowance requires both explicit enable and launch-authorization flags")
        if (not isinstance(allowed_recipes,list) or not 1 <= len(allowed_recipes) <= 16
                or any(not isinstance(item,str) or _CUSTOM_RECIPE.fullmatch(item) is None for item in allowed_recipes)
                or len(set(allowed_recipes)) != len(allowed_recipes)):
            raise ValueError("Allowed custom recipes must be 1 to 16 unique exact project.<identifier> names")
        if accelerator not in CUSTOM_ACCELERATORS:
            raise ValueError("A custom Kaggle allowance authorizes only an implemented accelerator: "
                             + ", ".join(CUSTOM_ACCELERATORS))
        if type(max_runs) is not int or not 1 <= max_runs <= CUSTOM_MAX_RUNS:
            raise ValueError(f"Custom run count must be from 1 to {CUSTOM_MAX_RUNS}")
        if type(max_runtime_seconds) is not int or not 60 <= max_runtime_seconds <= CUSTOM_MAX_RUNTIME_SECONDS:
            raise ValueError(f"Custom runtime must be from 60 to {CUSTOM_MAX_RUNTIME_SECONDS} seconds")
        if type(max_package_bytes) is not int or not 1_024 <= max_package_bytes <= CUSTOM_MAX_PACKAGE_BYTES:
            raise ValueError("Custom package size must be from 1 KB to the existing 22 MB private package limit")
        if type(max_input_bytes) is not int or not 1 <= max_input_bytes <= CUSTOM_MAX_INPUT_BYTES:
            raise ValueError(f"Custom pinned input must be from 1 byte to {CUSTOM_MAX_INPUT_BYTES} bytes")
        if type(max_output_bytes) is not int or not 4_096 <= max_output_bytes <= CUSTOM_MAX_OUTPUT_BYTES:
            raise ValueError(f"Custom output must be from 4 KB to {CUSTOM_MAX_OUTPUT_BYTES} bytes")
        profile=self._verified_runtime_profile(account_ref,username)
        proven=profile["python"] if profile is not None else None
        if target_python is not None and target_python!=proven:
            raise RuntimeError("A custom Kaggle allowance pins only the Python version this exact account already proved in its verified runtime profile")
        if proven is None:
            raise RuntimeError("Complete the reviewed Kaggle runtime diagnostic first: a custom allowance pins the Python version that exact account already proved in its verified runtime profile")
        if (enable or launch_authorized) and not self._identity_record(account_ref,username):
            raise RuntimeError("Run `ailab kaggle verify <account-ref>` and confirm the exact owner identity before enabling a custom Kaggle allowance")
        value={"version":CUSTOM_POLICY_VERSION,"enabled":bool(enable),"launch_authorized":bool(launch_authorized),
               "account_ref":account_ref,"username":username,"private":True,"accelerator":accelerator,
               "data_scope":"embedded-pinned-file","target_python":proven,
               "allowed_recipes":sorted(allowed_recipes),"max_runs":max_runs,
               "max_runtime_seconds":max_runtime_seconds,"max_package_bytes":max_package_bytes,
               "max_input_bytes":max_input_bytes,"max_output_bytes":max_output_bytes,
               "allowed_competitions":[],"allowed_datasets":[]}
        if not custom_policy_is_valid(value):
            raise ValueError("The custom Kaggle allowance is not a valid policy document")
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        temporary = self.custom_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(value, sort_keys=True, indent=2), encoding="utf-8")
        os.replace(temporary, self.custom_path)
        try: os.chmod(self.custom_path, 0o600)
        except OSError: pass
        return self.custom_status(account_ref)

    def custom_context(self, account_ref: str, username: str, manifest: Any,
                       manifest_sha256: Any = None) -> dict[str, Any] | None:
        """The pinned custom launch context, or None when this bundle is not an owner-declared contract.

        A custom manifest is authorized by the policy document only - never by a recipe
        name, an accelerator field or a caller's word - and every declared pin is
        revalidated here, before any external dispatch and again before the one save.
        """
        if not _custom_manifest(manifest):
            return None
        policy=self._read_custom_valid()
        if (account_ref!=policy["account_ref"] or username!=policy["username"]
                or not self._identity_record(account_ref,username)):
            raise RuntimeError("The custom Kaggle policy does not authorize this exact account identity")
        if not policy["enabled"] or not policy["launch_authorized"]:
            raise RuntimeError("The custom Kaggle workload policy is saved but is not enabled and launch-authorized")
        profile=self._verified_runtime_profile(account_ref,username)
        if profile is None or profile.get("python")!=policy["target_python"]:
            raise RuntimeError("The custom Kaggle policy requires the already verified runtime profile for this exact account")
        # A bundle can carry the policy digest it was packaged against, so an allowance
        # edited while the attempt was queued refuses the launch instead of silently
        # retargeting it. A bundle without the pin is the direct/local path only; the
        # queued approval path always sets it.
        pinned_policy=manifest.get("custom_policy_sha256")
        if pinned_policy is not None and pinned_policy!=custom_policy_digest(policy):
            raise RuntimeError("The bundle was packaged against a different custom Kaggle policy document")
        self._custom_verified_pins(policy,manifest,manifest_sha256)
        return {"mode":"custom","account_ref":account_ref,"username":username,
                "policy_sha256":custom_policy_digest(policy),"target_python":policy["target_python"],
                "allowed_recipes":list(policy["allowed_recipes"]),"max_runs":policy["max_runs"],
                "max_runtime_seconds":policy["max_runtime_seconds"],
                "max_package_bytes":policy["max_package_bytes"],
                "max_input_bytes":policy["max_input_bytes"],
                "max_output_bytes":policy["max_output_bytes"],
                "accelerator":policy["accelerator"]}

    def authorize_custom(self, account_ref: str, username: str, run_id: str, package_bytes: int,
                         manifest: dict[str, Any], manifest_sha256: str | None = None,
                         pinned_policy_sha256: str | None = None) -> dict[str, Any]:
        """Reserve exactly one custom attempt, after the intent's own policy digest still matches.

        The pinned digest is what the attempt was approved under: a policy edited after
        that approval refuses the launch instead of retargeting the queued intent.
        """
        context=self.custom_context(account_ref,username,manifest,manifest_sha256)
        if context is None:
            raise RuntimeError("A custom Kaggle launch requires an owner-declared module contract")
        if (not isinstance(pinned_policy_sha256,str) or _CUSTOM_DIGEST.fullmatch(pinned_policy_sha256) is None
                or pinned_policy_sha256!=context["policy_sha256"]):
            raise RuntimeError("The custom Kaggle policy is not the exact document this attempt was approved under")
        if not re.fullmatch(r"run_[a-f0-9]{32}",run_id):
            raise ValueError("Invalid custom execution attempt identity")
        if type(package_bytes) is not int or package_bytes>context["max_package_bytes"]:
            raise RuntimeError("Pinned deployment exceeds the custom Kaggle package limit")
        self.custom_reservations.mkdir(parents=True, exist_ok=True)
        reservation,lock_path=self._reservation_paths(self.custom_reservations,account_ref,run_id)
        self._acquire_reservation_lock(lock_path,"The custom Kaggle allowance is being reserved; retry only after explicit reconciliation")
        record_value={"account_ref":account_ref,"username":username,"run_id":run_id,
            "policy_version":CUSTOM_POLICY_VERSION,"kind":"custom","policy_sha256":context["policy_sha256"],
            "recipe":manifest["recipe"],"manifest_sha256":manifest_sha256,
            "source_sha256":manifest.get("source",{}).get("sha256"),"data_sha256":manifest.get("data_sha256"),
            "kernel_slug":f"{username}/ailab-{run_id[4:]}"}
        try:
            if self._used_in(self.custom_reservations,account_ref)>=context["max_runs"]:
                raise RuntimeError("The configured custom Kaggle run allowance is consumed; reconcile it before further work")
            self._write_reservation(reservation,record_value)
        finally:
            self._release_lock(lock_path)
        return context

    def release_proven_unsent_custom(self, account_ref: str, run_id: str) -> bool:
        """Release only a matching custom reservation when the final guard refused before POST."""
        return self._release_reservation(self.custom_reservations, account_ref, run_id)

    def _custom_verified_pins(self, policy: dict[str, Any], manifest: Any, manifest_sha256: Any) -> dict[str, Any]:
        """Revalidate every declared custom pin against the policy and the live project files.

        The manifest is the digest-verified deployment manifest, so this re-checks the
        owner declaration, the provider runtime, the resource bounds, the offline wheels
        and the exact bytes of the declared template and the single pinned input. Any
        difference refuses the attempt instead of re-pinning changed owner intent.
        """
        if not isinstance(manifest,dict):
            raise RuntimeError("Custom Kaggle authorization needs a verified bundle manifest")
        if manifest_sha256 is not None and (not isinstance(manifest_sha256,str)
                or _CUSTOM_DIGEST.fullmatch(manifest_sha256) is None):
            raise RuntimeError("Custom Kaggle authorization needs the exact verified manifest digest")
        if not _custom_manifest(manifest):
            raise RuntimeError("This attempt is not an owner-declared module contract for its exact recipe")
        recipe=manifest["recipe"];contract=manifest["module_contract"]
        if recipe not in policy["allowed_recipes"]:
            raise RuntimeError("The custom Kaggle policy does not allow this exact recipe")
        if (module_contract_sha256(contract)!=contract.get("contract_sha256")
                or contract.get("contract_sha256")!=manifest.get("module_contract_sha256")):
            raise RuntimeError("The declared module contract digest differs from its frozen manifest pin")
        task_kind=contract.get("task_kind")
        if (task_kind,manifest.get("notebook_type")) not in {("TRAINING","TRAINING"),("Processing","ETC")}:
            raise RuntimeError("The declared module contract does not match this attempt's task kind")
        if manifest.get("parent_run_id") is not None or manifest.get("resume_checkpoint") is not None:
            raise RuntimeError("A custom Kaggle attempt does not resume a parent run or checkpoint")
        if manifest.get("preflight",{}).get("enabled") is not True:
            raise RuntimeError("A custom Kaggle attempt requires its declared preflight to be enabled")
        limits=manifest.get("resource_limits") if isinstance(manifest.get("resource_limits"),dict) else {}
        if limits.get("device")!=_CUSTOM_DEVICE.get(policy["accelerator"]):
            raise RuntimeError("Pinned device does not match the accelerator this custom allowance authorized")
        if type(limits.get("timeout_seconds")) is not int or limits["timeout_seconds"]>policy["max_runtime_seconds"]:
            raise RuntimeError("Pinned runtime exceeds the custom Kaggle policy bound")
        if type(limits.get("max_output_bytes")) is not int or limits["max_output_bytes"]>policy["max_output_bytes"]:
            raise RuntimeError("Pinned output bound exceeds the custom Kaggle policy bound")
        target=manifest.get("target_runtime")
        if (not isinstance(target,dict) or target.get("provider")!="kaggle" or "mode" in target
                or target.get("python")!=policy["target_python"]):
            raise RuntimeError("Pinned target runtime differs from the custom Kaggle policy runtime")
        import hashlib
        template=contract.get("template")
        if (not isinstance(template,dict) or not isinstance(template.get("path"),str)
                or not isinstance(template.get("sha256"),str) or _CUSTOM_DIGEST.fullmatch(template["sha256"]) is None):
            raise RuntimeError("The declared module contract template pin is malformed")
        if hashlib.sha256(self._declared_project_bytes(template["path"],"agent_platform/workloads")).hexdigest()!=template["sha256"]:
            raise RuntimeError("The declared owner template differs from the approved contract pin")
        inputs=manifest.get("inputs") if isinstance(manifest.get("inputs"),dict) else {}
        files=inputs.get("files")
        if inputs.get("kind")!="file" or not isinstance(files,list) or len(files)!=1:
            raise RuntimeError("A custom Kaggle attempt packages exactly one pinned input file")
        item=files[0]
        if (not isinstance(item,dict) or not isinstance(item.get("source_path"),str)
                or item.get("path")!="input/"+Path(item["source_path"]).name
                or type(item.get("size_bytes")) is not int or item["size_bytes"]<1):
            raise RuntimeError("The pinned input entry is malformed")
        if item["size_bytes"]>policy["max_input_bytes"]:
            raise RuntimeError("The pinned input exceeds the custom Kaggle policy bound")
        data=self._declared_project_bytes(item["source_path"],"agent_platform/data")
        if hashlib.sha256(data).hexdigest()!=item.get("sha256") or len(data)!=item["size_bytes"]:
            raise RuntimeError("The pinned input file differs from the approved data pin")
        dependencies=manifest.get("dependencies") if isinstance(manifest.get("dependencies"),dict) else {}
        packages=dependencies.get("packages")
        if not isinstance(packages,list) or len(packages)>32:
            raise RuntimeError("Declared offline dependency wheels are malformed")
        for package in packages:
            if (not isinstance(package,dict) or not isinstance(package.get("name"),str)
                    or not isinstance(package.get("version"),str) or not isinstance(package.get("path"),str)
                    or not package["path"].startswith("wheelhouse/")
                    or "/" in package["path"][len("wheelhouse/"):] or not package["path"].endswith(".whl")
                    or not isinstance(package.get("sha256"),str)
                    or _CUSTOM_DIGEST.fullmatch(package["sha256"]) is None):
                raise RuntimeError("Declared offline dependency wheels are malformed")
        schema=manifest.get("result_schema");evaluation=manifest.get("evaluation")
        config=manifest.get("config");declared_config=contract.get("run_config")
        if (not isinstance(config,dict) or not isinstance(declared_config,dict)
                or any(config.get(key)!=value for key,value in declared_config.items())):
            raise RuntimeError("Pinned configuration differs from the declared owner run configuration")
        if task_kind=="TRAINING":
            declared_artifacts=contract.get("result_schema",{}).get("required_artifact_kinds")
            if (not isinstance(schema,dict) or schema.get("kind")!="registered-training-metric"
                    or not isinstance(evaluation,dict) or not evaluation
                    or schema.get("metric")!=evaluation.get("metric")
                    or schema.get("version")!=evaluation.get("version")
                    or schema.get("direction")!=evaluation.get("direction")
                    or not isinstance(declared_artifacts,list)
                    or not set(declared_artifacts).issubset(set(schema.get("required_artifact_kinds") or []))):
                raise RuntimeError("Custom Training result schema differs from its pinned evaluation contract")
        elif (not isinstance(schema,dict) or schema.get("kind")!="etc-task-output"
                or schema.get("metrics_allowed") is not False or evaluation!={}):
            raise RuntimeError("Custom Processing result schema must be the existing ETC output contract")
        return {"recipe":recipe,"task_kind":task_kind,"contract_sha256":contract["contract_sha256"],
                "input_source":item["source_path"],"input_sha256":item["sha256"],
                "input_bytes":item["size_bytes"],"package_count":len(packages)}

    def _declared_project_bytes(self, relative: str, allowed_prefix: str) -> bytes:
        """Read one declared project file inside its allowed directory, refusing escapes.

        The same containment rule the bundle reader applies: an absolute path, a parent
        escape or a link that resolves outside the allowed directory is refused, and only
        a regular file is read.
        """
        if not isinstance(relative,str) or not relative:
            raise RuntimeError("A declared project file path is invalid")
        allowed=(self.project_root/allowed_prefix).resolve()
        path=(self.project_root/relative).resolve()
        if path==allowed or allowed not in path.parents or not path.is_file():
            raise RuntimeError("A declared project file is missing or outside its allowed project directory")
        return path.read_bytes()

    def _read_custom_valid(self) -> dict[str, Any]:
        try: value = json.loads(self.custom_path.read_text(encoding="utf-8"))
        except (OSError, ValueError): raise RuntimeError("Configure a valid custom Kaggle workload policy first") from None
        if not custom_policy_is_valid(value): raise RuntimeError("The local custom Kaggle policy is invalid")
        return value

    def _verified_runtime_profile(self,account_ref,username):
        """The validated runtime-diagnostic profile for one exact account identity, or None.

        This is read-only local evidence that a reviewed diagnostic already proved:
        the exact account and username, one pinned Python version, the provider
        kernel/script/session identity and the three recorded digests. No caller
        supplies any of these values, and both the smoke policy and the custom
        workload policy accept a target Python only through this exact record.
        """
        try:profile=json.loads((self.runtime_dir/"kaggle-runtime-profile.json").read_text(encoding="utf-8"))
        except (OSError,ValueError):return None
        if not isinstance(profile,dict):return None
        if (profile.get("account_ref")!=account_ref or profile.get("username")!=username
                or not isinstance(profile.get("python"),str)
                or not re.fullmatch(r"\d{1,2}\.\d{1,2}(?:\.\d{1,3})?",profile["python"])
                or type(profile.get("version")) is not int or profile["version"]<=0
                or not isinstance(profile.get("kernel_id"),str) or not profile["kernel_id"]
                or type(profile.get("script_version_id")) is not int or profile["script_version_id"]<=0
                or type(profile.get("session_id")) is not int or profile["session_id"]<=0
                or not isinstance(profile.get("source_sha256"),str)
                or not re.fullmatch(r"[a-f0-9]{64}",profile["source_sha256"])
                or not isinstance(profile.get("manifest_sha256"),str)
                or not re.fullmatch(r"[a-f0-9]{64}",profile["manifest_sha256"])
                or not isinstance(profile.get("result_sha256"),str)
                or not re.fullmatch(r"[a-f0-9]{64}",profile["result_sha256"])
                or not isinstance(profile.get("run_id"),str)
                or not re.fullmatch(r"run_[a-f0-9]{32}",profile["run_id"])):
            return None
        return profile

    def _runtime_profile_matches(self,policy):
        if not isinstance(policy,dict):return False
        profile=self._verified_runtime_profile(policy.get("account_ref"),policy.get("username"))
        return bool(profile is not None and profile.get("python")==policy.get("target_python")
            and self._probe_refs_match(profile,policy)
            and profile.get("run_id")==policy.get("runtime_probe_run_id")
            and profile.get("manifest_sha256")==policy.get("runtime_probe_manifest_sha256"))

    @staticmethod
    def _probe_refs_match(profile,policy):
        """Bind the requested UUID slug and actual deterministic legacy title alias."""
        if not isinstance(profile,dict) or not isinstance(policy,dict):return False
        requested=profile.get("requested_slug");actual=profile.get("actual_ref")
        username=policy.get("username");run_id=profile.get("run_id")
        if not all(isinstance(item,str) for item in (requested,actual,username,run_id)):return False
        if not re.fullmatch(r"run_[a-f0-9]{32}",run_id):return False
        canonical=f"{username}/ailab-{run_id[4:]}"
        legacy=f"{username}/ailab-{run_id[-8:]}"
        return requested==canonical and actual in {canonical,legacy} and profile.get("kernel_slug")==actual

    def record_runtime_probe(self,account_ref,username,run_id,manifest,manifest_sha256,result,handle,result_sha256):
        """Pin exact Kaggle Python only after a reserved probe's verified outputs are collected."""
        policy=self._read_valid();runtime=manifest.get("target_runtime",{});environment=result.get("environment",{})
        python=environment.get("python") if isinstance(environment,dict) else None
        try:existing=json.loads((self.runtime_dir/"kaggle-runtime-profile.json").read_text(encoding="utf-8"))
        except (OSError,ValueError):existing={}
        if (policy.get("target_python") not in {None,"discover"} and isinstance(existing,dict)
                and existing.get("account_ref")==account_ref and existing.get("username")==username
                and existing.get("run_id")==run_id and existing.get("manifest_sha256")==manifest_sha256
                and existing.get("result_sha256")==result_sha256 and existing.get("python")==python
                and isinstance(handle,dict) and existing.get("requested_slug")==handle.get("slug")
                and existing.get("actual_ref")==handle.get("actual_ref")
                and existing.get("kernel_id")==str(handle.get("kernel_id"))
                and existing.get("version")==handle.get("version")
                and existing.get("script_version_id")==handle.get("script_version_id")
                and existing.get("session_id")==handle.get("session_id")):
            return {"target_python":python,"run_id":run_id,"version":existing.get("version")}
        expected_evaluation={"schema":"synthetic_mse","version":"1","metric":"mse","direction":"minimize",
                             "dataset":"synthetic","split":"held-out","scope":"one point"}
        pinned_evaluation=result.get("evaluation") if isinstance(result,dict) else None
        measurements=result.get("measurements") if isinstance(result,dict) else None
        if (policy.get("account_ref")!=account_ref or policy.get("username")!=username
                or policy.get("target_python")!="discover" or runtime.get("mode")!="runtime_probe"
                or manifest.get("recipe")!="training.linear_synthetic" or manifest.get("run_id")!=run_id
                or result.get("run_id")!=run_id or result.get("terminal_outcome")!="SUCCEEDED"
                or result.get("source_ref")!=manifest.get("source",{}).get("sha256")
                or pinned_evaluation!=manifest.get("evaluation") or not isinstance(pinned_evaluation,dict)
                or any(pinned_evaluation.get(key)!=value for key,value in expected_evaluation.items())
                or result.get("evaluation_ref")!=manifest.get("evaluation_sha256")
                or result.get("result_schema")!=manifest.get("result_schema")
                or result.get("preflight")!="PASSED"
                or not isinstance(measurements,dict) or type(measurements.get("mse")) not in {int,float}
                or not __import__("math").isfinite(measurements["mse"])
                or not isinstance(python,str) or not re.fullmatch(r"\d{1,2}\.\d{1,2}\.\d{1,3}",python)
                or not isinstance(environment,dict) or environment.get("device")!="cpu"
                or not re.fullmatch(r"[a-f0-9]{64}",str(manifest_sha256))
                or not re.fullmatch(r"[a-f0-9]{64}",str(result_sha256))):
            raise RuntimeError("Runtime diagnostic output does not satisfy the exact private CPU probe contract")
        if (not isinstance(handle,dict) or handle.get("account_ref")!=account_ref or handle.get("username")!=username
                or handle.get("slug")!=f"{username}/ailab-{run_id[4:]}"
                or handle.get("actual_ref") not in {handle.get("slug"),f"{username}/ailab-{run_id[-8:]}"}
                or type(handle.get("version")) is not int or handle["version"]<1
                or type(handle.get("kernel_id")) not in {str,int} or str(handle["kernel_id"])==""):
            raise RuntimeError("Runtime diagnostic has no exact saved Kaggle kernel/version identity")
        if (type(handle.get("script_version_id")) is not int or handle["script_version_id"]<=0
                or type(handle.get("session_id")) is not int or handle["session_id"]<=0):
            raise RuntimeError("Runtime diagnostic has no exact saved script-version/session identity")
        reservation=self.reservations/(self._reservation_name(account_ref)+"."+run_id+".json")
        try:reserved=json.loads(reservation.read_text(encoding="utf-8"))
        except (OSError,ValueError):raise RuntimeError("Runtime diagnostic has no durable one-use submission reservation") from None
        if (reserved.get("kind")!="runtime_probe" or reserved.get("account_ref")!=account_ref
                or reserved.get("username")!=username or reserved.get("run_id")!=run_id
                or reserved.get("kernel_slug")!=handle["slug"]
                or reserved.get("manifest_sha256")!=manifest_sha256
                or reserved.get("source_sha256")!=manifest.get("source",{}).get("sha256")):
            raise RuntimeError("Runtime diagnostic output differs from its exact durable reservation")
        profile={"account_ref":account_ref,"username":username,"python":python,
            "requested_slug":handle.get("slug"),"kernel_slug":handle.get("actual_ref"),
            "actual_ref":handle.get("actual_ref"),"kernel_id":str(handle["kernel_id"]),
            "version":handle["version"],"script_version_id":handle["script_version_id"],
            "session_id":handle["session_id"],"run_id":run_id,
            "source_sha256":manifest["source"]["sha256"],"manifest_sha256":manifest_sha256,
            "result_sha256":result_sha256,"observed_at":datetime.now(timezone.utc).isoformat()}
        self.runtime_dir.mkdir(parents=True,exist_ok=True)
        self._atomic_json(self.runtime_dir/"kaggle-runtime-profile.json",profile)
        updated=dict(policy);updated["target_python"]=python;updated["runtime_probe_run_id"]=run_id
        updated["runtime_probe_manifest_sha256"]=manifest_sha256
        self._atomic_json(self.path,updated)
        return {"target_python":python,"run_id":run_id,"version":handle["version"]}

    @staticmethod
    def _atomic_json(path,value):
        path.parent.mkdir(parents=True,exist_ok=True);temporary=path.with_suffix(path.suffix+".tmp")
        with temporary.open("w",encoding="utf-8") as stream:
            json.dump(value,stream,sort_keys=True,separators=(",",":"),allow_nan=False)
            stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,path)
        try:os.chmod(path,0o600)
        except OSError:pass

    def credential(self, account_ref: str, username: str) -> dict[str, str]:
        if not self._safe_identity(account_ref):
            raise RuntimeError("Registered Kaggle account reference is invalid")
        if not self.account_root.is_dir():
            raise RuntimeError("The configured Kaggle account root is not an existing directory")
        registry_path = self.account_root / "accounts.json"
        try:
            registry = json.loads(registry_path.read_text(encoding="utf-8"))
            row = registry["accounts"][account_ref]
        except (OSError, ValueError, KeyError, TypeError):
            raise RuntimeError("Register the exact Kaggle account in the ignored local accounts.json file") from None
        if not isinstance(row, dict) or row.get("username") != username:
            raise RuntimeError("Local account metadata does not match this attempt's pinned Kaggle username")
        token_path = (self.account_root / account_ref).resolve()
        if token_path.parent != self.account_root or not token_path.is_file():
            raise RuntimeError("The registered account token file is missing or outside the configured account root")
        try:
            raw = token_path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise RuntimeError("The registered account token file is unreadable") from None
        token = raw
        if raw.startswith("{"):
            try:
                document = json.loads(raw)
                token = document.get("key", "") if isinstance(document, dict) else ""
            except ValueError:
                token = ""
        if not isinstance(token, str) or not re.fullmatch(r"KGAT_[A-Za-z0-9_-]{20,512}", token):
            raise RuntimeError("The account file does not contain a supported Kaggle API token; secret contents were not displayed")
        result={"api_token": token, "account_ref": account_ref, "username": username}
        cookie_ref=row.get("cookie_file")
        if isinstance(cookie_ref,str) and cookie_ref:
            cookie_path=(self.account_root/cookie_ref).resolve()
            if cookie_path.is_relative_to(self.account_root) and cookie_path.is_file():
                result["cookie_file"]=str(cookie_path)
        return result

    @staticmethod
    def _reservation_name(account_ref: str) -> str:
        import hashlib
        return hashlib.sha256(account_ref.encode()).hexdigest() + ".json"

    @staticmethod
    def _reservation_paths(directory: Path, account_ref: str, run_id: str) -> tuple[Path, Path]:
        """The one-use reservation file and its exclusive lock, inside one policy's own directory."""
        name=KaggleLaunchGate._reservation_name(account_ref)
        return directory/(name+"."+run_id+".json"), directory/(name+".lock")

    @staticmethod
    def _acquire_reservation_lock(lock_path: Path, busy_message: str) -> None:
        try: lock_fd=os.open(lock_path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
        except FileExistsError as exc: raise RuntimeError(busy_message) from exc
        os.close(lock_fd)

    @staticmethod
    def _release_lock(lock_path: Path) -> None:
        try:lock_path.unlink()
        except OSError:pass

    @staticmethod
    def _write_reservation(reservation: Path, record_value: dict[str, Any]) -> None:
        record=json.dumps(record_value,sort_keys=True)
        fd = os.open(reservation, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(record)
            stream.flush()
            os.fsync(stream.fileno())

    def _used(self, account_ref: str) -> int:
        return self._used_in(self.reservations, account_ref)

    def _used_in(self, directory: Path, account_ref: str) -> int:
        """One allowance is counted per policy directory, so two policies never share a spend."""
        if not self._safe_identity(account_ref) or not directory.is_dir():return 0
        prefix=self._reservation_name(account_ref)+".run_"
        return sum(1 for path in directory.glob(prefix+"*.json") if path.is_file())

    def release_proven_unsent(self, account_ref: str, run_id: str) -> bool:
        """Release only a matching reservation when the final guard refused before POST."""
        return self._release_reservation(self.reservations, account_ref, run_id)

    def _release_reservation(self, directory: Path, account_ref: str, run_id: str) -> bool:
        if not self._safe_identity(account_ref) or not re.fullmatch(r"run_[a-f0-9]{32}",str(run_id)):
            return False
        path=directory/(self._reservation_name(account_ref)+"."+run_id+".json")
        try:
            record=json.loads(path.read_text(encoding="utf-8"))
            if record.get("account_ref")!=account_ref or record.get("run_id")!=run_id:return False
            path.unlink()
            return True
        except (OSError,ValueError,AttributeError):
            return False

    @staticmethod
    def _safe_identity(value: str) -> bool:
        return safe_identity(value)

    def _read_valid(self) -> dict[str, Any]:
        try: value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError): raise RuntimeError("Configure a valid local Kaggle smoke policy first") from None
        if not self._valid(value): raise RuntimeError("Local Kaggle smoke policy is invalid")
        return value

    @classmethod
    def _valid(cls, value: Any) -> bool:
        return policy_is_valid(value)
