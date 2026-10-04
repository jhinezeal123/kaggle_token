"""Local, one-attempt policy gate for the first private Kaggle smoke.

The gate contains no credential. Its file and one-use reservation live under
the ignored runtime directory; the credential remains in the existing
account-specific token file.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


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
