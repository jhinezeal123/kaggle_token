"""Kaggle adapter boundary. Remote submission is owner-gated and off by default."""
from __future__ import annotations

import json
import os
import re
import uuid
import hashlib
import time
import shutil
import tempfile
import codecs
from datetime import datetime, timezone
from pathlib import Path
from pathlib import PurePosixPath
from typing import Any, Callable

from agent_platform.execution.bundle import load_verified
from agent_platform.infrastructure.kaggle_bundle import build_private_package
from agent_platform.infrastructure.kaggle_gate import CUSTOM_MAX_ARTIFACT_BYTES, CUSTOM_MAX_RESULT_BYTES, KaggleLaunchGate
from agent_platform.ports.notebook_env import CancellationReceipt, LaunchReceipt, LogDelta, OutputManifest, RunObservation, MonitorPolicy


# The one explicit provider kernel-run vocabulary this adapter recognizes. The names
# are what _status_name unwraps from the exact provider payload (a status object's
# ``name`` field, upper-cased); the pinned SDK's KernelWorkerStatus enum supplies
# them, so no numeric value is mapped or invented here. A state outside these sets is
# never accepted as evidence about an attempt: an unrecognized status stays UNKNOWN.
# A cancel acknowledgement is an ACTIVE state - it proves the request was seen, never
# that the session reached a terminal outcome.
_ACTIVE_STATUSES = frozenset({
    "QUEUED", "STARTING", "RUNNING", "NEW_SCRIPT", "CANCEL_REQUESTED", "CANCEL_ACKNOWLEDGED"})
_TERMINAL_STATUSES = frozenset({
    "COMPLETE", "COMPLETED", "SUCCEEDED", "FAILED", "ERROR", "CANCELLED", "CANCELED", "TIMED_OUT"})
_SUCCESS_STATUSES = frozenset({"COMPLETE", "COMPLETED", "SUCCEEDED"})
_FAILURE_STATUSES = frozenset({"ERROR", "FAILED"})
_CANCELLED_STATUSES = frozenset({"CANCELLED", "CANCELED"})
_RECOGNIZED_STATUSES = _ACTIVE_STATUSES | _TERMINAL_STATUSES


def _strict_json(value: str) -> Any:
    def pairs(items):
        result={}
        for key,item in items:
            if key in result:raise ValueError("Duplicate JSON field")
            result[key]=item
        return result
    def invalid_constant(_):raise ValueError("Invalid JSON constant")
    return json.loads(value,object_pairs_hook=pairs,parse_constant=invalid_constant)


def _normalized_notebook(value: str) -> dict[str, Any]:
    parsed=_strict_json(value)
    if not isinstance(parsed,dict) or not isinstance(parsed.get("cells"),list):
        raise ValueError("Notebook source is not a valid notebook document")
    for cell in parsed["cells"]:
        if not isinstance(cell,dict):raise ValueError("Notebook contains an invalid cell")
        source=cell.get("source")
        if isinstance(source,list) and all(isinstance(part,str) for part in source):
            cell["source"]="".join(source)
        elif not isinstance(source,str):
            raise ValueError("Notebook cell source has an invalid representation")
    return parsed


def _same_notebook_source(sent: str, observed: str) -> bool:
    try:
        left=json.dumps(_normalized_notebook(sent),sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False)
        right=json.dumps(_normalized_notebook(observed),sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False)
        return left==right
    except (TypeError,ValueError,UnicodeError):return False


def _normalized_notebook_sha256(value: str) -> str:
    normalized=_normalized_notebook(value)
    canonical=json.dumps(normalized,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _actual_ref_allowed(value: dict[str, Any], actual_ref: Any) -> bool:
    username=value.get("username");run_id=value.get("run_id")
    if not isinstance(username,str) or not isinstance(run_id,str):return False
    requested=f"{username}/ailab-{run_id.removeprefix('run_')}"
    if isinstance(value.get("new_title"),str):
        return actual_ref==requested and value["new_title"]==requested.split("/",1)[1]
    # Only pre-fix durable intents lack new_title; their exact title was
    # deterministically `AILab <last-eight-run-id>`.
    old_title=f"{username}/ailab-{run_id[-8:]}"
    return actual_ref in {requested,old_title}


def _remote_ref(value: dict[str, Any]) -> str:
    ref=value.get("actual_ref") or value.get("slug")
    if not _actual_ref_allowed(value,ref):
        raise ValueError("Kaggle handle has no exact verified provider ref")
    return ref


def _project_exact_output_files(raw_files: Any,kernel_id: int,session_id: int) -> list[dict[str,Any]]:
    if not isinstance(raw_files,list) or len(raw_files)>1000:
        raise RuntimeError("Kaggle exact-session output listing is malformed or exceeds its bound")
    files=[]
    for item in raw_files:
        if not isinstance(item,dict):raise RuntimeError("Kaggle output listing contains a malformed record")
        if item.get("kernelId")!=kernel_id or item.get("kernelSessionId")!=session_id:
            raise RuntimeError("Kaggle output file is not bound to the exact verified session")
        path=item.get("fullPath")
        if not isinstance(path,str) or not path or len(path)>1024:
            raise RuntimeError("Kaggle exact-session output path is invalid")
        path_parts=PurePosixPath(path.replace("\\","/")).parts
        try:output_at=path_parts.index("ailab_bundle")
        except ValueError:continue
        if output_at+1>=len(path_parts) or path_parts[output_at+1]!="output":continue
        output_parts=path_parts[output_at+1:]
        if not output_parts or any(part in {".",".."} for part in output_parts):
            raise RuntimeError("Kaggle exact-session output path traverses outside the output directory")
        name=item.get("name");url=item.get("downloadUrl");size=item.get("contentLength")
        if (not isinstance(name,str) or not name or len(name)>255 or PurePosixPath(path.replace("\\","/")).name!=name
                or not isinstance(url,str) or len(url)>2048 or type(size) is not int or size<0 or size>100_000_000):
            raise RuntimeError("Kaggle exact-session output metadata is invalid")
        files.append({"name":name,"full_path":path,"url":url,"size":size,
                      "file_type":item.get("fileType") if isinstance(item.get("fileType"),str) else ""})
    return files


def _safe_output_path(bundle: Path,relative: str,*,create_parent: bool=False) -> Path:
    def linked(path: Path) -> bool:
        junction=getattr(path,"is_junction",None)
        return path.is_symlink() or (callable(junction) and junction())
    root=bundle.resolve();parts=PurePosixPath(relative).parts
    if not parts or parts[0]!="output" or any(part in {".",".."} for part in parts):
        raise ValueError("Kaggle artifact path is outside the declared output directory")
    output=root/"output"
    if linked(output):raise ValueError("Bundle output directory cannot be a symlink or junction")
    if create_parent:output.mkdir(exist_ok=True)
    if output.exists() and output.resolve().parent!=root:
        raise ValueError("Bundle output directory resolves outside its pinned bundle")
    current=output
    for part in parts[1:-1]:
        current=current/part
        if linked(current):raise ValueError("Nested output directories cannot be symlinks or junctions")
        if create_parent:current.mkdir(exist_ok=True)
        if current.exists() and (not current.is_dir() or output.resolve() not in current.resolve().parents):
            raise ValueError("Nested output directory resolves outside the pinned output root")
    target=current/parts[-1]
    if linked(target):raise ValueError("Output artifact cannot replace or follow a symlink or junction")
    if target.exists() and output.resolve() not in target.resolve().parents:
        raise ValueError("Output artifact resolves outside the pinned output root")
    return target


def _session_log_delta(generation: str,cursor: str,records: list[dict[str,Any]],limit: int,observed: datetime) -> LogDelta:
    encoded=[json.dumps(item,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode("utf-8")+b"\n" for item in records]
    snapshot=b"".join(encoded)
    try:
        if not cursor:offset=0;prior_digest=""
        elif ":" in cursor:
            raw_offset,prior_digest=cursor.split(":",1);offset=int(raw_offset)
        else:offset=int(cursor);prior_digest=""
    except (TypeError,ValueError):offset=0;prior_digest=""
    gap=False
    if (offset<0 or offset>len(snapshot)
            or (prior_digest and hashlib.sha256(snapshot[:offset]).hexdigest()[:16]!=prior_digest)):
        gap=True;offset=0
    boundaries=[0]
    for item in encoded:boundaries.append(boundaries[-1]+len(item))
    if offset not in boundaries:
        gap=True;offset=0
    first=boundaries.index(offset)
    selected=records[first:first+limit]
    consumed=sum(len(item) for item in encoded[first:first+len(selected)])
    next_offset=offset+consumed
    entries=tuple({"text":item["data"],"level":"ERROR" if "err" in item["stream_name"].lower() else "INFO"}
                  for item in selected if item["data"])
    return LogDelta(generation,f"{next_offset}:{hashlib.sha256(snapshot[:next_offset]).hexdigest()[:16]}",
                    entries,first+len(selected)<len(records),observed,gap=gap)


class KaggleNotebookEnv:
    """Prepare exact private deployments; remote I/O requires an explicit G1 policy."""

    def __init__(self, package_root: Path, account_snapshot: Callable[[str], dict[str, Any] | None],
                 credential_resolver: Callable[[str], dict[str, str]], *,
                 remote_launch_enabled: bool = False, client_factory=None,
                 launch_gate: KaggleLaunchGate | None = None) -> None:
        self.package_root = package_root.resolve()
        self.account_snapshot = account_snapshot
        self.credential_resolver = credential_resolver
        self.remote_launch_enabled = remote_launch_enabled
        self.client_factory = client_factory
        self.package_root.mkdir(parents=True, exist_ok=True)
        self.launch_gate = launch_gate

    def monitor_policy(self, handle: str) -> MonitorPolicy:
        self._handle(handle)
        return MonitorPolicy(detached=True, initial_poll_seconds=3.0, maximum_poll_seconds=30.0)

    @staticmethod
    def _save_intent(value: dict[str, Any]) -> None:
        attempt_root=Path(value["package_path"]).parent
        intent=dict(value)
        intent["intent_sha256"]=hashlib.sha256(json.dumps(intent,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()
        destination=attempt_root/"intent.json"
        if destination.exists():
            current=json.loads(destination.read_text(encoding="utf-8"))
            if current != intent:
                raise ValueError("Kaggle immutable attempt intent already exists with different content")
            return
        temporary=attempt_root/"intent.json.tmp"
        with temporary.open("x",encoding="utf-8") as stream:
            stream.write(json.dumps(intent,sort_keys=True,separators=(",",":")))
            stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,destination)
        try:os.chmod(destination,0o600)
        except OSError:pass

    @staticmethod
    def _save_receipt(intent_path: Path, receipt: dict[str, Any]) -> None:
        stored_intent=json.loads(intent_path.read_text(encoding="utf-8"))
        intent_digest=stored_intent.pop("intent_sha256",None)
        if intent_digest!=hashlib.sha256(json.dumps(stored_intent,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest():
            raise ValueError("Cannot persist a Kaggle receipt without a valid immutable intent")
        safe={key:receipt.get(key) for key in ("version","script_version_id","kernel_id","session_id","actual_ref","receipt_source_sha256")}
        if type(safe["version"]) is not int or safe["version"] < 1:
            raise ValueError("Kaggle provider receipt must contain an exact positive version")
        if safe["actual_ref"] is not None:
            original=json.loads(intent_path.read_text(encoding="utf-8"))
            if not _actual_ref_allowed(original,safe["actual_ref"]):
                raise ValueError("Kaggle receipt ref differs from the requested or deterministic legacy title ref")
        payload={**safe,"intent_sha256":intent_digest,"verified_at":datetime.now(timezone.utc).isoformat()}
        destination=intent_path.with_name("receipt.json")
        if destination.exists():
            previous=json.loads(destination.read_text(encoding="utf-8"))
            previous_digest=previous.pop("receipt_sha256",None)
            if (previous_digest!=hashlib.sha256(json.dumps(previous,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()
                    or previous.get("intent_sha256")!=intent_digest):
                raise ValueError("Existing Kaggle receipt is not valid for this immutable intent")
            for key in ("version","script_version_id","kernel_id","session_id","actual_ref","receipt_source_sha256"):
                old=previous.get(key);new=payload.get(key)
                if old is not None and new is not None and old!=new:
                    raise ValueError("Refusing to overwrite a conflicting verified Kaggle receipt")
                if old is not None:payload[key]=old
            if all(payload.get(key)==previous.get(key) for key in ("version","script_version_id","kernel_id","session_id","actual_ref","receipt_source_sha256")):
                return
        payload["receipt_sha256"]=hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()
        temporary=intent_path.with_name("receipt.json.tmp")
        with temporary.open("w",encoding="utf-8") as stream:
            stream.write(json.dumps(payload,sort_keys=True,separators=(",",":")))
            stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,destination)
        try:os.chmod(destination,0o600)
        except OSError:pass

    def _handle(self, raw: str) -> dict[str, Any]:
        try:
            value = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("Kaggle execution handle is malformed") from exc
        if value.get("adapter") != "kaggle-v1" or not isinstance(value.get("attempt_id"), str):
            raise ValueError("Handle is not a Kaggle execution identity")
        if not isinstance(value.get("slug"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}/ailab-[a-f0-9]{32}", value["slug"]):
            raise ValueError("Kaggle execution handle has no exact private kernel slug")
        attempt_root=(self.package_root/value["attempt_id"]).resolve()
        if attempt_root.parent!=self.package_root:
            raise ValueError("Kaggle execution handle escapes its private package directory")
        intent_path=attempt_root/"intent.json"
        try:intent=json.loads(intent_path.read_text(encoding="utf-8"))
        except (OSError,ValueError) as exc:raise ValueError("Kaggle execution handle has no durable immutable submission intent") from exc
        integrity=intent.pop("intent_sha256",None)
        canonical=json.dumps(intent,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
        if integrity!=__import__("hashlib").sha256(canonical).hexdigest():
            raise ValueError("Kaggle submission intent failed its integrity check")
        for key in ("adapter","attempt_id","run_id","account_ref","username","slug","new_title","bundle_ref",
                    "manifest_sha256","archive_sha256","package_path","package_sha256","private"):
            if value.get(key)!=intent.get(key):
                raise ValueError("Kaggle handle differs from the exact durable submission intent")
        receipt_path=intent_path.with_name("receipt.json")
        receipt={}
        if receipt_path.exists():
            receipt=json.loads(receipt_path.read_text(encoding="utf-8"))
            digest=receipt.pop("receipt_sha256",None)
            if digest!=hashlib.sha256(json.dumps(receipt,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest():
                raise ValueError("Kaggle provider receipt failed its integrity check")
            if receipt.get("intent_sha256")!=integrity:
                raise ValueError("Kaggle provider receipt belongs to a different immutable attempt intent")
        for key in ("version","script_version_id","kernel_id","session_id"):
            explicit=value.get(key)
            recorded=receipt.get(key)
            if explicit is not None and recorded is not None and explicit!=recorded:
                raise ValueError("Kaggle handle conflicts with the verified provider receipt")
            if explicit is not None and recorded is None and explicit!=intent.get(key):
                raise ValueError("Kaggle handle contains provider identity not present in its durable receipt")
            value[key]=recorded if explicit is None else explicit
        explicit_ref=value.get("actual_ref");recorded_ref=receipt.get("actual_ref")
        if explicit_ref is not None and recorded_ref is not None and explicit_ref!=recorded_ref:
            raise ValueError("Kaggle handle conflicts with the verified provider ref receipt")
        if explicit_ref is not None and not _actual_ref_allowed(intent,explicit_ref):
            raise ValueError("Kaggle handle has an unapproved provider ref")
        value["actual_ref"]=recorded_ref if explicit_ref is None else explicit_ref
        value["receipt_source_sha256"]=receipt.get("receipt_source_sha256")
        value["script_version_id"]=receipt.get("script_version_id")
        package_path=Path(intent["package_path"]).resolve()
        if package_path.parent!=attempt_root or not package_path.is_file():
            raise ValueError("Kaggle package file is missing or outside its private attempt directory")
        if __import__("hashlib").sha256(package_path.read_bytes()).hexdigest()!=intent["package_sha256"]:
            raise ValueError("Kaggle package changed after the durable submission intent was recorded")
        return value

    def prepare(self, bundle_ref: str, run_id: str, manifest_sha256: str,
                context: dict[str, Any] | None = None) -> str:
        context = context or {}
        account_ref = context.get("account_ref")
        if not isinstance(account_ref, str) or not account_ref:
            raise ValueError("Kaggle execution requires a pinned canonical account reference")
        pinned_username = context.get("account_username")
        if not isinstance(pinned_username, str) or not pinned_username:
            raise ValueError("Kaggle execution must pin the verified username in its immutable run intent")
        account = self.account_snapshot(account_ref)
        if (not isinstance(account, dict) or account.get("account_ref") != account_ref
                or account.get("provider") != "kaggle"
                or not isinstance(account.get("username"), str) or account.get("username") != pinned_username):
            raise RuntimeError("The selected account metadata does not match; verify its exact token identity before submission")
        package = build_private_package(bundle_ref, manifest_sha256, account["username"], run_id)
        custom = None
        if self.launch_gate is not None:
            # The package carries the digest-verified deployment manifest, so the
            # owner-declared custom contract is revalidated here - before any
            # credential, client or network use - and its exact policy digest is
            # pinned into the durable intent below. A policy edited after this point
            # refuses the launch instead of retargeting the queued attempt.
            custom = self.launch_gate.custom_context(account_ref, pinned_username,
                                                     package["manifest"], manifest_sha256)
        attempt_id = uuid.uuid4().hex
        destination = (self.package_root / attempt_id).resolve()
        if destination.parent != self.package_root:
            raise ValueError("Kaggle package path escaped the private deployment store")
        destination.mkdir(mode=0o700)
        notebook_path = destination / "kernel.ipynb"
        temporary = destination / "kernel.ipynb.tmp"
        temporary.write_text(package["text"], encoding="utf-8")
        os.replace(temporary, notebook_path)
        try:
            os.chmod(notebook_path, 0o600)
        except OSError:
            pass
        value = {"adapter": "kaggle-v1", "attempt_id": attempt_id, "run_id": run_id,
                 "account_ref": account_ref, "username": pinned_username, "slug": package["slug"],
                 "new_title": package["slug"].split("/",1)[1], "actual_ref": None,
                 "bundle_ref": str(Path(bundle_ref).resolve()), "manifest_sha256": manifest_sha256,
                 "archive_sha256": package["archive_sha256"], "package_path": str(notebook_path),
                 "package_sha256": __import__("hashlib").sha256(package["text"].encode("utf-8")).hexdigest(),
                 "private": True, "version": None, "kernel_id": None, "session_id": None,
                 "logs_capability": "PAGINATED_REPLAY", "checkpoint_capability": "POST_TERMINAL_ONLY"}
        if custom is not None:
            value["custom_policy_sha256"] = custom["policy_sha256"]
        self._save_intent(value)
        return json.dumps(value, sort_keys=True, separators=(",", ":"))

    def submit(self, handle: str, *, before_submit=None) -> LaunchReceipt:
        value = self._handle(handle)
        if value.get("version"):
            # A prior worker may have persisted a receipt then crashed before
            # acknowledging the app job. Reuse that exact attempt; never SAVE again.
            return LaunchReceipt(value["run_id"],json.dumps(value,sort_keys=True,separators=(",",":")),
                                 datetime.now(timezone.utc))
        custom_policy_sha256 = value.get("custom_policy_sha256")
        if not self._remote_enabled(custom_policy_sha256 is not None):
            raise RuntimeError("Remote Kaggle submission is disabled until the owner completes the G1 policy gate"
                               if custom_policy_sha256 is None else
                               "Remote Kaggle submission is disabled until the owner enables the custom Kaggle workload policy")
        credential = self.credential_resolver(value["account_ref"])
        if (not isinstance(credential, dict)
                or not isinstance(credential.get("api_token"), str) or not credential["api_token"]):
            raise RuntimeError("The registered Kaggle token does not verify the account pinned to this attempt")
        factory = self.client_factory
        if factory is None:
            from agent_platform.infrastructure.kaggle_sdk_client import KaggleSdkAccountClient
            factory = KaggleSdkAccountClient
        client = factory(value["username"], credential["api_token"])
        try:
            identity = client.identity()
            if identity.get("active") is not True or identity.get("username") != value["username"]:
                raise RuntimeError("The exact Kaggle token introspects to a different account than this saved run")
            policy = None
            if self.launch_gate is None:
                raise RuntimeError("No local G1 policy gate is configured")
            package=build_private_package(value["bundle_ref"],value["manifest_sha256"],value["username"],value["run_id"])
            if custom_policy_sha256 is None:
                policy=self.launch_gate.authorize(value["account_ref"],value["username"],value["run_id"],
                                                   package["archive_size_bytes"],package["manifest"],
                                                   manifest_sha256=value["manifest_sha256"])
            else:
                # The intent's own policy digest is required: an edited policy refuses
                # this attempt before the one mutating request instead of retargeting it.
                policy=self.launch_gate.authorize_custom(value["account_ref"],value["username"],value["run_id"],
                                                         package["archive_size_bytes"],package["manifest"],
                                                         manifest_sha256=value["manifest_sha256"],
                                                         pinned_policy_sha256=custom_policy_sha256)
            # The provider option follows the accelerator this exact attempt was authorized
            # for, and only then: a CPU document can never produce a GPU request.
            request = {"slug": value["slug"], "new_title": value.get("new_title") or f"AILab {value['run_id'][-8:]}",
                       "text": Path(value["package_path"]).read_text(encoding="utf-8"),
                       "kernel_type": "notebook", "language": "python", "is_private": True,
                       "enable_internet": False,"enable_gpu":policy.get("accelerator")=="GPU","enable_tpu":False,
                       "session_timeout_seconds":policy["max_runtime_seconds"],
                       "kernel_execution_type":"SAVE_AND_RUN_ALL",
                       "dataset_data_sources":[],"competition_data_sources":[],
                       "kernel_data_sources":[],"model_data_sources":[]}
            if before_submit is not None:
                try:
                    before_submit()
                except BaseException:
                    # The final durable guard proved no provider POST was
                    # attempted, so this exact local allowance can be freed.
                    if custom_policy_sha256 is None:
                        self.launch_gate.release_proven_unsent(value["account_ref"],value["run_id"])
                    else:
                        self.launch_gate.release_proven_unsent_custom(value["account_ref"],value["run_id"])
                    raise
            response = client.save_kernel(request)  # exactly one mutating request; never retried here
        finally:
            client.close()
        value.update(version=response["version_number"], kernel_id=response.get("kernel_id"),
                     actual_ref=response["ref"])
        receipt_source_sha256=_normalized_notebook_sha256(Path(value["package_path"]).read_text(encoding="utf-8"))
        cookie_file=credential.get("cookie_file")
        if isinstance(cookie_file,str) and Path(cookie_file).is_file():
            try:
                resolved=_bounded_remote_call("agent_platform.infrastructure.kaggle_notebook_env:_resolve_exact_session",
                    (cookie_file,value["username"],_remote_ref(value),value["version"]),5)
                if (isinstance(resolved,dict)
                        and type(resolved.get("kernel_id")) is int
                        and resolved.get("kernel_version_number")==value["version"]
                        and type(resolved.get("script_version_id")) is int
                        and resolved["script_version_id"]>0
                        and type(resolved.get("kernel_session_id")) is int
                        and resolved["kernel_session_id"]>0
                        and (value.get("kernel_id") is None or value["kernel_id"]==resolved["kernel_id"])):
                    value.update(kernel_id=resolved["kernel_id"],script_version_id=resolved["script_version_id"],
                                 session_id=resolved["kernel_session_id"])
            except Exception:
                # Save was acknowledged at an exact version. The run remains
                # monitorable, but cancellation is unavailable until an exact
                # version/session mapping is recovered; never launch again.
                pass
        attempt_root=Path(value["package_path"]).parent
        self._save_receipt(attempt_root/"intent.json",{"version":value["version"],
            "script_version_id":value.get("script_version_id"),"kernel_id":value.get("kernel_id"),
            "session_id":value.get("session_id"),"actual_ref":value.get("actual_ref"),
            "receipt_source_sha256":receipt_source_sha256})
        return LaunchReceipt(value["run_id"], json.dumps(value, sort_keys=True, separators=(",", ":")),
                             datetime.now(timezone.utc))

    def inspect(self, handle: str) -> RunObservation:
        value = self._handle(handle)
        if not value.get("version"):
            try:
                value=self._recover_save_receipt(value)
            except Exception as exc:
                # The exact attempt is still unproven, so nothing is relabelled and
                # nothing is re-submitted. The bounded reconciliation cause travels
                # outward instead of being swallowed, so an operator can tell a
                # rejected provider state from a missing web session or a refused
                # source proof without reading local logs.
                cause=self._safe_detail(str(exc))
                detail="The exact private Kaggle attempt could not yet be proven; no resubmission was made"
                return RunObservation("UNKNOWN", datetime.now(timezone.utc),
                                      detail=f"{detail} ({cause})" if cause else detail)
            if not value.get("version"):
                return RunObservation("UNKNOWN", datetime.now(timezone.utc), detail="Submission response was not durably reconciled for this exact kernel version")
        try:
            credential=self.credential_resolver(value["account_ref"])
            cookie_file=credential.get("cookie_file") if isinstance(credential,dict) else None
            if not isinstance(cookie_file,str) or not cookie_file:
                return RunObservation("UNKNOWN",datetime.now(timezone.utc),detail="No exact account web session is available to inspect this Kaggle version")
            snapshot=_bounded_remote_call("agent_platform.infrastructure.kaggle_notebook_env:_read_exact_remote_view",
                (cookie_file,value["username"],_remote_ref(value),value["version"],value.get("kernel_id")),timeout=7)
            if not isinstance(snapshot,dict):raise RuntimeError("Exact Kaggle version view is malformed")
            if (type(snapshot.get("script_version_id")) is not int or snapshot["script_version_id"]<=0
                    or type(snapshot.get("kernel_session_id")) is not int or snapshot["kernel_session_id"]<=0
                    or type(snapshot.get("kernel_id")) is not int or snapshot["kernel_id"]<=0):
                raise RuntimeError("Exact Kaggle version/session identity is incomplete")
            if (value.get("kernel_id") is not None and snapshot["kernel_id"]!=value["kernel_id"]
                    or value.get("session_id") is not None and snapshot["kernel_session_id"]!=value["session_id"]
                    or value.get("script_version_id") is not None and snapshot["script_version_id"]!=value["script_version_id"]):
                raise RuntimeError("Kaggle version/session identity changed from its verified receipt")
            self._save_receipt(Path(value["package_path"]).parent/"intent.json",{
                "version":value["version"],"script_version_id":snapshot["script_version_id"],
                "kernel_id":snapshot["kernel_id"],"session_id":snapshot["kernel_session_id"],
                "actual_ref":_remote_ref(value),"receipt_source_sha256":value.get("receipt_source_sha256")})
        except Exception as exc:
            return RunObservation("UNKNOWN",datetime.now(timezone.utc),detail=self._safe_detail(str(exc)) or "Exact Kaggle run status is temporarily unavailable")
        value.update(kernel_id=snapshot["kernel_id"],script_version_id=snapshot["script_version_id"],
                     session_id=snapshot["kernel_session_id"])
        # The exact attempt is now proven: the durable version, the account web
        # session, the canonical ref and the exact positive kernel/script/session
        # ids all agreed with the saved receipt. Only here may the canonical ref
        # and the exact session id travel outward as opaque provider identity; an
        # UNKNOWN observation above emits neither.
        identity={"remote_ref":_remote_ref(value),"remote_run_id":str(snapshot["kernel_session_id"])}
        status=str(snapshot.get("status") or "UNKNOWN").upper()
        observed=datetime.now(timezone.utc)
        detail=self._safe_detail(snapshot.get("failure_message"))
        if status in _ACTIVE_STATUSES:
            return RunObservation("RUNNING",observed,detail=("Provider acknowledged cancel request; awaiting exact terminal status" if status=="CANCEL_ACKNOWLEDGED" else detail or "Kaggle kernel is active"),**identity)
        if status in _SUCCESS_STATUSES:
            return RunObservation("SUCCEEDED",observed,**identity)
        if status in _FAILURE_STATUSES:
            return RunObservation("FAILED",observed,detail=detail or "Kaggle reported a failed kernel version",**identity)
        if status in _CANCELLED_STATUSES:
            return RunObservation("CANCELLED",observed,detail=detail,**identity)
        if status=="TIMED_OUT":
            return RunObservation("TIMED_OUT",observed,detail=detail or "Kaggle reported that the exact session timed out",**identity)
        # An unrecognized status is not a proven observation of this attempt, so it
        # carries no identity even though the version and session ids resolved.
        return RunObservation("UNKNOWN",observed,detail="Kaggle returned an unrecognized status for the exact kernel version")

    def _recover_save_receipt(self, value: dict[str, Any]) -> dict[str, Any]:
        """Adopt only an exact private slug/version whose protected notebook matches intent."""
        credential=self.credential_resolver(value["account_ref"])
        client=self._client(value,credential)
        title=value.get("new_title")
        if not isinstance(title,str):title=f"AILab {value['run_id'][-8:]}"
        candidate_slug=re.sub(r"\s+","-",title.strip().lower())
        candidate_ref=f"{value['username']}/{candidate_slug}"
        if not _actual_ref_allowed(value,candidate_ref):
            raise RuntimeError("Saved title does not map to the requested or deterministic legacy private slug")
        try:remote=client.get_kernel(value["username"],candidate_slug)
        finally:client.close()
        expected=Path(value["package_path"]).read_text(encoding="utf-8")
        source=remote.get("source") if isinstance(remote,dict) else None
        if (remote.get("ref")!=candidate_ref or remote.get("author")!=value["username"]
                or remote.get("is_private") is not True or type(remote.get("version_number")) is not int
                or remote["version_number"]<1 or not isinstance(source,str)
                or not _same_notebook_source(expected,source)
                or type(remote.get("kernel_id")) is not int or remote["kernel_id"]<=0):
            raise RuntimeError("Remote kernel source does not prove this exact private attempt")
        version=remote["version_number"]
        if version!=1:
            raise RuntimeError("Unique Kaggle attempt has an unexpected version history")
        credential=self.credential_resolver(value["account_ref"])
        cookie_file=credential.get("cookie_file") if isinstance(credential,dict) else None
        if not isinstance(cookie_file,str) or not cookie_file:
            raise RuntimeError("Exact Kaggle source is proven but no account web session is available for version recovery")
        exact=_bounded_remote_call("agent_platform.infrastructure.kaggle_notebook_env:_read_exact_remote_view",
            (cookie_file,value["username"],candidate_ref,version,remote.get("kernel_id")),timeout=7)
        if not isinstance(exact,dict) or exact.get("status") not in _RECOGNIZED_STATUSES:
            raise RuntimeError("Exact Kaggle history does not identify a known version/session state")
        # The receipt is durable evidence, so the exact ids it records are proven here at
        # the boundary and never adopted from a read that does not agree with this attempt.
        kernel_id=remote["kernel_id"]
        script_version_id=exact.get("script_version_id")
        session_id=exact.get("kernel_session_id")
        if (type(exact.get("kernel_id")) is not int or exact["kernel_id"]!=kernel_id
                or type(exact.get("version")) is not int or exact["version"]!=version
                or type(script_version_id) is not int or script_version_id<=0
                or type(session_id) is not int or session_id<=0):
            raise RuntimeError("Exact Kaggle history does not prove this version's kernel, script version and session")
        source_digest=_normalized_notebook_sha256(source)
        attempt_root=Path(value["package_path"]).parent
        self._save_receipt(attempt_root/"intent.json",{"version":version,
            "script_version_id":script_version_id,"kernel_id":kernel_id,
            "session_id":session_id,"actual_ref":candidate_ref,"receipt_source_sha256":source_digest})
        value.update(version=version,script_version_id=script_version_id,kernel_id=kernel_id,
                     session_id=session_id,
                     actual_ref=candidate_ref,receipt_source_sha256=source_digest)
        return value

    def pull_logs(self, handle: str, cursor: str, limit: int, *, final: bool = False) -> LogDelta:
        value=self._handle(handle)
        if not 1 <= limit <= 500:
            raise ValueError("Kaggle log page limit is outside the supported bound")
        actual_ref=_remote_ref(value)
        generation=f"{actual_ref}:v{value.get('version')}:s{value.get('session_id')}"
        if not value.get("version") or not value.get("session_id"):
            return LogDelta(generation,cursor,(),False,datetime.now(timezone.utc))
        credential=self.credential_resolver(value["account_ref"])
        cookie_file=credential.get("cookie_file") if isinstance(credential,dict) else None
        if not isinstance(cookie_file,str) or not cookie_file:
            raise RuntimeError("Exact-session log collection requires the pinned account web session")
        client=self._client(value,credential)
        try:
            session_logs=getattr(client,"session_logs",None)
            if callable(session_logs):
                records=session_logs(value["session_id"])
                if not isinstance(records,list):raise RuntimeError("Kaggle session log response is malformed")
                return _session_log_delta(generation,cursor,records,limit,datetime.now(timezone.utc))
        finally:client.close()
        snapshot=_bounded_remote_call("agent_platform.infrastructure.kaggle_notebook_env:_read_exact_remote_view",
            (cookie_file,value["username"],actual_ref,value["version"],value.get("kernel_id")),timeout=7)
        states=_RECOGNIZED_STATUSES
        if (not isinstance(snapshot,dict) or snapshot.get("kernel_session_id")!=value["session_id"]
                or snapshot.get("script_version_id")!=value.get("script_version_id")
                or snapshot.get("status") not in states):
            raise RuntimeError("Kaggle log snapshot does not belong to the exact pinned version and session")
        terminal=snapshot["status"] in _TERMINAL_STATUSES
        if final and not terminal:
            raise RuntimeError("Final Kaggle log drain requires an exact terminal session observation")
        log_item=next((item for item in snapshot.get("files",[])
                       if item.get("full_path")=="ailab_bundle/output/runner.log"),None)
        if log_item is None:
            return LogDelta(generation,cursor,(),False,datetime.now(timezone.utc))
        if log_item["size"]>1_000_000:
            raise RuntimeError("Kaggle runner log exceeds its pinned output byte limit")
        client=self._client(value,credential)
        try:raw=client.download_output(log_item["url"],max_bytes=1_000_000)
        finally:client.close()
        if len(raw)!=log_item["size"]:
            raise RuntimeError("Kaggle runner log length differs from its exact session listing")
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            # An incomplete trailing code point is expected while a RUNNING
            # notebook appends its snapshot; malformed interior bytes remain
            # a provider error.
            if not (not terminal and exc.reason=="unexpected end of data" and exc.end==len(raw)):
                raise RuntimeError("Kaggle runner log is not valid UTF-8") from exc
        try:
            if not cursor:offset=0;prior_digest=""
            elif ":" in str(cursor):
                raw_offset,prior_digest=str(cursor).split(":",1);offset=int(raw_offset)
            else:offset=int(cursor);prior_digest=""
        except (TypeError,ValueError):offset=0;prior_digest=""
        gap=False
        if offset<0 or offset>len(raw) or (prior_digest and hashlib.sha256(raw[:offset]).hexdigest()[:16]!=prior_digest):
            gap=True;offset=0
        remainder=raw[offset:]
        decoder=codecs.getincrementaldecoder("utf-8")("strict")
        try:text=decoder.decode(remainder,final=terminal)
        except UnicodeDecodeError as exc:raise RuntimeError("Kaggle runner log is not valid UTF-8") from exc
        buffered=decoder.getstate()[0]
        complete_byte_count=len(remainder)-len(buffered)
        complete_bytes=remainder[:complete_byte_count]
        complete_text=complete_bytes.decode("utf-8")
        chunks=complete_text.splitlines(keepends=True)
        if terminal and complete_byte_count<len(remainder):
            raise RuntimeError("Terminal Kaggle log ended inside a UTF-8 code point")
        if not terminal and chunks and not chunks[-1].endswith(("\n","\r")):
            chunks.pop()
        # Kaggle exposes a replay snapshot, not a stable upstream delta cursor.
        chosen=chunks[:limit]
        consumed_bytes=len("".join(chosen).encode("utf-8"))
        entries=tuple({"text":line.rstrip("\r\n"),"level":"INFO"} for line in chosen if line.rstrip("\r\n"))
        next_offset=offset+consumed_bytes
        next_cursor=f"{next_offset}:{hashlib.sha256(raw[:next_offset]).hexdigest()[:16]}"
        more=len(chosen)<len(chunks)
        return LogDelta(generation,next_cursor,entries,more,datetime.now(timezone.utc),gap=gap)

    def request_cancel(self, handle: str) -> CancellationReceipt:
        value = self._handle(handle)
        if not isinstance(value.get("session_id"), int) or value["session_id"] <= 0:
            return CancellationReceipt(acknowledged=False, terminal_confirmed=False, not_sent=True)
        # A later launch-policy change must never disable a safety stop for an
        # already-authorized, exactly pinned attempt.
        try:
            credential=self.credential_resolver(value["account_ref"])
            client=self._client(value,credential)
        except Exception:
            return CancellationReceipt(acknowledged=False,terminal_confirmed=False,not_sent=True)
        try:client.cancel_session(value["session_id"])
        finally:client.close()
        return CancellationReceipt(acknowledged=True,terminal_confirmed=False)

    def collect(self, handle: str) -> OutputManifest:
        value=self._handle(handle)
        if not value.get("version"):raise RuntimeError("Cannot collect outputs without the exact saved Kaggle version")
        status=self.inspect(handle)
        if status.state!="SUCCEEDED":raise RuntimeError("Kaggle output collection requires the exact version to be COMPLETE")
        bundle=Path(value["bundle_ref"]).resolve()
        if not bundle.is_dir():raise RuntimeError("Pinned local bundle is unavailable for Kaggle output validation")
        credential=self.credential_resolver(value["account_ref"])
        cookie_file=credential.get("cookie_file") if isinstance(credential,dict) else None
        if not isinstance(cookie_file,str) or not cookie_file:
            raise RuntimeError("Exact Kaggle output collection requires the pinned account web session")
        snapshot=_bounded_remote_call("agent_platform.infrastructure.kaggle_notebook_env:_read_exact_remote_view",
            (cookie_file,value["username"],_remote_ref(value),value["version"],value.get("kernel_id")),timeout=7)
        if (not isinstance(snapshot,dict) or snapshot.get("status") not in {"COMPLETE","COMPLETED","SUCCEEDED"}
                or snapshot.get("kernel_session_id")!=value.get("session_id")
                or snapshot.get("script_version_id")!=value.get("script_version_id")):
            raise RuntimeError("Exact Kaggle version no longer proves the completed saved session")
        client=self._client(value,credential)
        try:
            remote_files={}
            for item in snapshot.get("files",[]):
                path=item["full_path"]
                parts=PurePosixPath(path.replace("\\","/")).parts
                try:bundle_at=parts.index("ailab_bundle")
                except ValueError:continue
                if bundle_at+1>=len(parts) or parts[bundle_at+1]!="output":continue
                relative_parts=parts[bundle_at+1:]
                if not relative_parts or any(part in {".",".."} for part in relative_parts):
                    raise ValueError("Kaggle output path escaped the declared bundle output directory")
                relative=PurePosixPath(*relative_parts).as_posix()
                if item["name"]!=PurePosixPath(path.replace("\\","/")).name:
                    raise RuntimeError("Kaggle output filename differs from its pinned output path")
                if relative in remote_files and remote_files[relative].get("url")!=item["url"]:
                    raise RuntimeError("Kaggle returned conflicting files for one pinned output path")
                remote_files[relative]={"file_name":relative,"url":item["url"],"size":item["size"]}
            if "output/result.json" not in remote_files:
                raise RuntimeError("Kaggle completed without the protected result.json output")
            manifest=load_verified(bundle,value["manifest_sha256"])
            declared_cap=manifest.get("resource_limits",{}).get("max_output_bytes",100_000_000)
            if type(declared_cap) is not int or declared_cap<1:
                raise RuntimeError("Pinned bundle has no valid output collection byte limit")
            collection_cap=min(100_000_000,declared_cap)
            result_item=remote_files["output/result.json"]
            if result_item["size"]>min(CUSTOM_MAX_RESULT_BYTES,collection_cap):
                raise RuntimeError("Kaggle result exceeds the pinned collection byte limit")
            result_bytes=client.download_output(result_item["url"],max_bytes=min(CUSTOM_MAX_RESULT_BYTES,collection_cap))
            if len(result_bytes)!=result_item["size"]:
                raise RuntimeError("Kaggle result length differs from the exact session listing")
            try:result_hint=json.loads(result_bytes.decode("utf-8"))
            except (UnicodeError,ValueError) as exc:raise RuntimeError("Kaggle result envelope is malformed") from exc
            if not isinstance(result_hint,dict) or result_hint.get("run_id")!=value["run_id"]:
                raise RuntimeError("Kaggle result identifies a different run")
            records=result_hint.get("artifacts")
            if not isinstance(records,list):raise RuntimeError("Kaggle result artifact list is malformed")
            # Preserve the protected runtime evidence alongside user-declared
            # outputs. These files are fetched from the exact session snapshot,
            # not reconstructed from coordinator-side state.
            needed={"output/result.json","output/completion.json","output/runner.log","output/telemetry.jsonl"}
            if manifest.get("preflight",{}).get("enabled"):needed.add("output/preflight.json")
            for record in records:
                if not isinstance(record,dict) or not isinstance(record.get("path"),str):
                    raise RuntimeError("Kaggle result contains an invalid artifact reference")
                artifact_path=PurePosixPath(record["path"])
                if artifact_path.is_absolute() or ".." in artifact_path.parts:
                    raise RuntimeError("Kaggle result artifact path traversal was rejected")
                if artifact_path.parts and artifact_path.parts[0]=="output":
                    needed.add(artifact_path.as_posix())
            with tempfile.TemporaryDirectory(prefix=".kaggle-collect-",dir=bundle.parent) as temporary:
                stage=Path(temporary)/"bundle"
                shutil.copytree(bundle,stage,ignore=shutil.ignore_patterns("output"))
                stage_output=stage/"output";stage_output.mkdir()
                total=0
                for relative in sorted(needed):
                    item=remote_files.get(relative)
                    if item is None:raise RuntimeError(f"Kaggle output is missing required file {relative}")
                    if item["size"]>min(CUSTOM_MAX_ARTIFACT_BYTES,collection_cap-total):
                        raise RuntimeError("Kaggle output exceeds the pinned collection byte limit")
                    raw=result_bytes if relative=="output/result.json" else client.download_output(
                        item["url"],max_bytes=min(CUSTOM_MAX_ARTIFACT_BYTES,collection_cap-total))
                    if len(raw)!=item["size"]:raise RuntimeError("Kaggle output byte length differs from the exact session listing")
                    total+=len(raw)
                    if total>collection_cap:
                        raise RuntimeError("Kaggle outputs exceed the configured collection byte bound")
                    destination=stage/relative
                    if stage not in destination.resolve().parents:
                        raise ValueError("Kaggle output path escaped the staged bundle")
                    destination.parent.mkdir(parents=True,exist_ok=True)
                    destination.write_bytes(raw)
                from agent_platform.execution.runner import validate_result
                result=validate_result(stage_output/"result.json",value["manifest_sha256"])
                after=_bounded_remote_call("agent_platform.infrastructure.kaggle_notebook_env:_read_exact_remote_view",
                    (cookie_file,value["username"],_remote_ref(value),value["version"],value.get("kernel_id")),timeout=7)
                if (not isinstance(after,dict) or after.get("status") not in {"COMPLETE","COMPLETED","SUCCEEDED"}
                        or after.get("kernel_session_id")!=snapshot.get("kernel_session_id")
                        or after.get("script_version_id")!=snapshot.get("script_version_id")):
                    raise RuntimeError("Kaggle exact output identity changed during collection")
                # A repeat may add newly requested protected files to an
                # earlier partial collection, but never replace evidence that
                # was already verified for this exact run.
                for item in stage_output.rglob("*"):
                    if not item.is_file():continue
                    current=_safe_output_path(bundle,"output/"+item.relative_to(stage_output).as_posix(),create_parent=True)
                    if current.is_file():
                        if current.read_bytes()!=item.read_bytes():
                            raise RuntimeError("Previously collected Kaggle evidence conflicts with this exact output")
                        continue
                    current.parent.mkdir(parents=True,exist_ok=True)
                    temporary=current.with_name(current.name+"."+uuid.uuid4().hex+".tmp")
                    with temporary.open("xb") as stream:
                        stream.write(item.read_bytes());stream.flush();os.fsync(stream.fileno())
                    os.replace(temporary,current)
        finally:client.close()
        if manifest.get("target_runtime",{}).get("mode")=="runtime_probe":
            if self.launch_gate is None:
                raise RuntimeError("Runtime diagnostic cannot pin a target without its local launch gate")
            result_sha256=hashlib.sha256((bundle/"output"/"result.json").read_bytes()).hexdigest()
            self.launch_gate.record_runtime_probe(value["account_ref"],value["username"],value["run_id"],
                manifest,value["manifest_sha256"],result,value,result_sha256)
        artifacts_by_path={item["path"]:dict(item) for item in result["artifacts"]}
        for relative,kind in (("output/result.json","result"),("output/preflight.json","preflight"),
                              ("output/completion.json","completion"),("output/runner.log","log"),
                              ("output/telemetry.jsonl","telemetry")):
            file=bundle/relative
            if file.is_file() and relative not in artifacts_by_path:
                artifacts_by_path[relative]={"kind":kind,"path":relative,
                    "sha256":hashlib.sha256(file.read_bytes()).hexdigest(),"size_bytes":file.stat().st_size}
        artifacts=tuple({**item,"local_path":item["path"]} for item in artifacts_by_path.values())
        return OutputManifest(value["run_id"],result,artifacts)

    def collect_checkpoint(self, handle: str) -> dict[str, Any] | None:
        value=self._handle(handle)
        observed=self.inspect(handle)
        if observed.state not in {"CANCELLED","FAILED","TIMED_OUT"}:
            return None
        bundle=Path(value["bundle_ref"]).resolve()
        if not bundle.is_dir():raise RuntimeError("Pinned local bundle is unavailable for checkpoint validation")
        manifest=load_verified(bundle,value["manifest_sha256"])
        if manifest.get("notebook_type")!="TRAINING":return None
        credential=self.credential_resolver(value["account_ref"])
        cookie_file=credential.get("cookie_file") if isinstance(credential,dict) else None
        if not isinstance(cookie_file,str) or not cookie_file:
            raise RuntimeError("Exact Kaggle checkpoint collection requires the pinned account web session")
        actual_ref=_remote_ref(value)
        snapshot=_bounded_remote_call("agent_platform.infrastructure.kaggle_notebook_env:_read_exact_remote_view",
            (cookie_file,value["username"],actual_ref,value["version"],value.get("kernel_id")),timeout=7)
        if (not isinstance(snapshot,dict) or snapshot.get("status") not in {"ERROR","FAILED","CANCELLED","CANCELED","TIMED_OUT"}
                or snapshot.get("kernel_session_id")!=value.get("session_id")
                or snapshot.get("script_version_id")!=value.get("script_version_id")):
            raise RuntimeError("Kaggle checkpoint is not bound to the exact stopped session")
        item=next((record for record in snapshot.get("files",[])
                   if record.get("full_path")=="ailab_bundle/output/checkpoint.json"),None)
        if item is None:return None
        cap=manifest.get("resource_limits",{}).get("max_output_bytes",100_000_000)
        if type(cap) is not int or cap<1 or item["size"]>min(cap,8_000_000):
            raise RuntimeError("Kaggle checkpoint exceeds the pinned output limit")
        client=self._client(value,credential)
        try:raw=client.download_output(item["url"],max_bytes=min(cap,8_000_000))
        finally:client.close()
        if len(raw)!=item["size"]:raise RuntimeError("Kaggle checkpoint length differs from its exact session listing")
        try:payload=json.loads(raw.decode("utf-8"))
        except (UnicodeError,ValueError) as exc:raise RuntimeError("Kaggle checkpoint is malformed") from exc
        state=payload.get("state") if isinstance(payload,dict) else None
        if not isinstance(state,dict):raise RuntimeError("Kaggle checkpoint state is missing")
        canonical=json.dumps(state,sort_keys=True,separators=(",",":"),allow_nan=False).encode("utf-8")
        if payload.get("sha256")!=hashlib.sha256(canonical).hexdigest():
            raise RuntimeError("Kaggle checkpoint's internal state hash does not match")
        expected=(manifest.get("source",{}).get("sha256"),manifest.get("data_sha256"),
                  manifest.get("evaluation_sha256"),manifest.get("compatibility_sha256"))
        actual=(state.get("code_sha256"),state.get("data_sha256"),state.get("evaluation_sha256"),state.get("compatibility_sha256"))
        if actual!=expected:raise RuntimeError("Kaggle checkpoint differs from its pinned code/data/evaluation contract")
        if type(state.get("step")) is not int or state["step"]<1 or state["step"]>=manifest.get("config",{}).get("steps",0):
            raise RuntimeError("Kaggle checkpoint has no resumable completed step")
        from agent_platform.execution.runner import _target_python_matches
        if not _target_python_matches(manifest,state.get("environment",{}).get("python")):
            raise RuntimeError("Kaggle checkpoint runtime differs from its pinned target environment")
        destination=_safe_output_path(bundle,"output/checkpoint.json",create_parent=True)
        if destination.exists() and destination.read_bytes()!=raw:
            raise RuntimeError("Previously collected checkpoint conflicts with this exact stopped session")
        if not destination.exists():
            temporary=destination.with_name(destination.name+"."+uuid.uuid4().hex+".tmp")
            with temporary.open("xb") as stream:stream.write(raw);stream.flush();os.fsync(stream.fileno())
            os.replace(temporary,destination)
        return {"kind":"checkpoint","path":"output/checkpoint.json",
                "sha256":hashlib.sha256(raw).hexdigest(),"size_bytes":len(raw)}

    def _client(self,value,credential=None):
        credential=credential or self.credential_resolver(value["account_ref"])
        if not isinstance(credential,dict) or not isinstance(credential.get("api_token"),str) or not credential["api_token"]:
            raise RuntimeError("No usable Kaggle API credential is registered for this exact account")
        factory=self.client_factory
        if factory is None:
            from agent_platform.infrastructure.kaggle_sdk_client import KaggleSdkAccountClient
            factory=KaggleSdkAccountClient
        client=factory(value["username"],credential["api_token"])
        identity=client.identity()
        if identity.get("active") is not True or identity.get("username")!=value["username"]:
            client.close()
            raise RuntimeError("The Kaggle token identity changed after this run was pinned")
        return client

    def _remote_enabled(self, custom: bool = False):
        if self.launch_gate is not None:
            if custom:
                # A custom attempt is enabled by its own explicit document only;
                # the G1 smoke policy is never widened to cover it.
                return self.launch_gate.custom_status().get("enabled") is True
            return self.launch_gate.status().get("enabled") is True
        return self.remote_launch_enabled

    @staticmethod
    def _safe_detail(value):
        if not isinstance(value,str):return None
        safe=" ".join(value.split())[:300]
        if any(token in safe.casefold() for token in ("kgat_","bearer ","token=","cookie=")):
            return "Kaggle reported a provider error; inspect the account's authorized status details"
        return safe


def _resolve_exact_session(cookie_file, username, slug, version, include_view=False):
    import sys
    for parent in Path(cookie_file).resolve().parents:
        if (parent/"web_session.py").is_file():
            if str(parent) not in sys.path:sys.path.insert(0,str(parent))
            break
    import web_session
    if web_session.identify_user(cookie_file)!=username:
        raise RuntimeError("Selected web-session belongs to a different pinned Kaggle account")
    if not isinstance(slug,str) or slug.split("/",1)[0]!=username or slug.count("/")!=1:
        raise RuntimeError("Exact Kaggle owner/ref is malformed")
    owner,kernel_slug=slug.split("/",1)
    view=_api_i_read(cookie_file,web_session,"kernels.LegacyKernelsService/GetKernelViewModel",
        {"authorUserName":owner,"kernelSlug":kernel_slug,"tab":"output"})
    kernel=view.get("kernel") if isinstance(view,dict) else None
    kernel_id=kernel.get("id") if isinstance(kernel,dict) else None
    if type(kernel_id) is not int or kernel_id<=0:
        raise RuntimeError("Kaggle exact kernel view omitted its owner-bound ID")
    count=view.get("totalVersionCount",1)
    if type(count) is not int or count<1 or count>200:
        raise RuntimeError("Kaggle kernel version history exceeds the bounded exact lookup")
    response=_api_i_read(cookie_file,web_session,"kernels.KernelsService/ListKernelVersions",
        {"kernelId":kernel_id,"sortOption":"VERSION_ID","pageSize":count})
    items=response.get("items") if isinstance(response,dict) else None
    if not isinstance(items,list) or len(items)>200:
        raise RuntimeError("Kaggle exact version history is malformed or exceeds its bound")
    matches=[]
    for item in items:
        ver=item.get("version") if isinstance(item,dict) else None
        run=item.get("run") if isinstance(item,dict) else None
        if isinstance(ver,dict) and ver.get("versionNumber")==version:
            if (type(ver.get("id")) is not int or ver["id"]<=0 or not isinstance(run,dict)
                    or type(run.get("id")) is not int or run["id"]<=0
                    or run.get("kernelId",kernel_id)!=kernel_id):
                raise RuntimeError("Kaggle exact version history lacks its matching kernel session")
            matches.append({"kernel_id":kernel_id,"kernel_version_number":version,
                "script_version_id":ver["id"],"kernel_session_id":run["id"],"status":_status_name(run.get("status"))})
    if len(matches)!=1:raise RuntimeError("Kaggle history did not resolve exactly one requested version")
    if include_view:matches[0]["_view"]=view
    return matches[0]


def _read_exact_remote_view(cookie_file,username,exact_ref,version,expected_kernel_id=None):
    """Read one cookie-authenticated kernel version and its matching session/output metadata."""
    import sys
    for parent in Path(cookie_file).resolve().parents:
        if (parent/"web_session.py").is_file():
            if str(parent) not in sys.path:sys.path.insert(0,str(parent))
            break
    import web_session
    if not isinstance(exact_ref,str) or exact_ref.split("/",1)[0]!=username or exact_ref.count("/")!=1:
        raise RuntimeError("Exact Kaggle owner/ref is malformed")
    owner,slug=exact_ref.split("/",1)
    resolved=_resolve_exact_session(cookie_file,username,exact_ref,version,include_view=True)
    if (not isinstance(resolved,dict) or resolved.get("kernel_version_number")!=version
            or type(resolved.get("kernel_id")) is not int or resolved["kernel_id"]<=0
            or type(resolved.get("script_version_id")) is not int or resolved["script_version_id"]<=0
            or type(resolved.get("kernel_session_id")) is not int or resolved["kernel_session_id"]<=0
            or (expected_kernel_id is not None and resolved["kernel_id"]!=expected_kernel_id)):
        raise RuntimeError("Kaggle history did not resolve the exact pinned kernel version and session")
    view=resolved.pop("_view")
    kernel=view.get("kernel") if isinstance(view,dict) else None
    run=view.get("kernelRun") if isinstance(view,dict) else None
    if (not isinstance(kernel,dict) or not isinstance(run,dict)
            or type(kernel.get("id")) is not int or kernel["id"]!=resolved["kernel_id"]
            or not isinstance(kernel.get("author"),dict) or kernel["author"].get("userName")!=username
            or kernel.get("isPrivate") is not True
            or kernel.get("slug") not in {slug,exact_ref}
            or type(view.get("currentVersionNumber")) is not int or view["currentVersionNumber"]!=version
            or type(run.get("id")) is not int or run["id"]!=resolved["kernel_session_id"]
            or type(run.get("kernelId")) is not int or run["kernelId"]!=resolved["kernel_id"]
            or type(run.get("kernelVersionNumber")) is not int or run["kernelVersionNumber"]!=version):
        raise RuntimeError("Kaggle output view does not match the exact pinned owner, version, kernel, and session")
    view_status=_status_name(run.get("status"))
    history_status=_status_name(resolved.get("status"))
    if not isinstance(view_status,str) or not isinstance(history_status,str):
        raise RuntimeError("Kaggle exact version history is missing its status evidence")
    try:
        status_response=_api_i_read(cookie_file,web_session,"kernels.KernelsService/GetKernelStatus",
            {"kernelSessionId":resolved["kernel_session_id"],"existingStatus":0})
        status=_status_name(status_response.get("status") if isinstance(status_response,dict) else None)
    except RuntimeError as exc:
        # An observed 404 from the exact session endpoint may be replaced only
        # by matching terminal status in the exact current view and version history.
        terminal={"COMPLETE","FAILED","CANCELLED","CANCELED","ERROR","TIMED_OUT"}
        if ("HTTP 404" not in str(exc) or history_status not in terminal
                or view_status!=history_status):
            raise
        status=history_status
    if not isinstance(status,str):
        raise RuntimeError("Kaggle exact session status is unavailable")
    terminal=_TERMINAL_STATUSES
    if ((status in terminal) != (history_status in terminal)
            or (status in terminal and status!=history_status)
            or ((view_status in terminal) != (history_status in terminal))
            or (view_status in terminal and view_status!=history_status)):
        raise RuntimeError("Kaggle exact status, view, and version history disagree")
    files=_project_exact_output_files(view.get("outputFiles") or [],resolved["kernel_id"],resolved["kernel_session_id"])
    return {"kernel_id":resolved["kernel_id"],"script_version_id":resolved["script_version_id"],
            "kernel_session_id":resolved["kernel_session_id"],"version":version,
            "status":status,"history_status":history_status,"files":files}


def _status_name(value):
    if isinstance(value,dict):value=value.get("name")
    return value.upper() if isinstance(value,str) else None


def _api_i_read(cookie_file,web_session,method,body):
    import urllib.request
    import urllib.error
    import urllib.parse
    jar=web_session.cookie_jar(cookie_file)
    class RejectRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self,*_args,**_kwargs):return None
    opener=urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar),RejectRedirect)
    xsrf=next((cookie.value for name in ("XSRF-TOKEN","CSRF-TOKEN")
               for cookie in jar if cookie.name==name and cookie.value),None)
    if not xsrf:raise RuntimeError("The selected Kaggle web session lacks its required CSRF token")
    request=urllib.request.Request("https://www.kaggle.com/api/i/"+method,
        data=json.dumps(body,separators=(",",":"),allow_nan=False).encode("utf-8"),method="POST",
        headers={"User-Agent":"Mozilla/5.0","X-XSRF-TOKEN":urllib.parse.unquote(xsrf),
                 "Content-Type":"application/json"})
    try:
        with opener.open(request,timeout=3) as response:raw=response.read(8_000_001)
    except urllib.error.HTTPError as exc:raise RuntimeError(f"Kaggle {method} exact read returned HTTP {exc.code}") from None
    if len(raw)>8_000_000:raise RuntimeError("Kaggle exact read exceeded the response byte bound")
    try:value=json.loads(raw.decode("utf-8"))
    except (UnicodeError,ValueError) as exc:raise RuntimeError("Kaggle exact read returned malformed JSON") from exc
    if not isinstance(value,dict):raise RuntimeError("Kaggle exact read returned a non-object response")
    return value


def _bounded_child_call(target: str, args: tuple[Any, ...], timeout: float):
    from agent_platform.infrastructure.kaggle_sdk_client import _bounded_child_call as invoke
    return invoke(target,args,timeout)


def _bounded_remote_call(target: str,args: tuple[Any,...],timeout: float):
    ok,value=_bounded_child_call(target,args,timeout)
    if ok:return value
    if isinstance(value,dict):
        category=value.get("category");status=value.get("http_status")
        if isinstance(category,str) and type(status) is int:
            raise RuntimeError(f"Kaggle read returned HTTP {status} ({category})")
    raise RuntimeError(f"Kaggle bounded read failed ({value})")
