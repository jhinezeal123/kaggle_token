"""Protected harness shared by generated notebooks and the scoped local process."""
from __future__ import annotations
import hashlib, importlib.util, json, math, os, shutil, subprocess, sys, tempfile, time, venv, uuid
import re
from pathlib import Path
from .bundle import CHECKPOINT_VALIDATION_STRUCTURED, load_verified, sha256

# The single local size bound for one structured checkpoint record: it is enforced
# both on already-read bytes and, by the bundle store, on declared sizes and real
# file sizes before any read.
MAX_CHECKPOINT_BYTES = 20_000_000

def _python_pin_matches(actual, expected, *, major_minor=False):
    if not isinstance(actual,str) or not re.fullmatch(r"\d{1,2}\.\d{1,2}\.\d{1,3}",actual):return False
    if not isinstance(expected,str):return False
    if major_minor and re.fullmatch(r"\d{1,2}\.\d{1,2}",expected):
        return actual.split(".")[:2]==expected.split(".")
    return actual==expected

def _target_python_matches(manifest,actual):
    runtime=manifest.get("target_runtime",{})
    if runtime.get("mode")=="runtime_probe":
        return (runtime.get("provider")=="kaggle" and runtime.get("python")=="discover"
            and manifest.get("recipe")=="training.linear_synthetic"
            and manifest.get("dependencies",{}).get("packages")==[]
            and isinstance(actual,str) and bool(re.fullmatch(r"\d{1,2}\.\d{1,2}\.\d{1,3}",actual)))
    return _python_pin_matches(actual,runtime.get("python"),major_minor=runtime.get("provider")=="kaggle")

def verify_dependencies(bundle:Path, expected_manifest_sha256:str):
    manifest=load_verified(bundle,expected_manifest_sha256)
    runtime=manifest.get("target_runtime",{})
    python_pin=(runtime.get("python") if runtime.get("provider")=="kaggle"
                else manifest["dependencies"].get("python"))
    actual=f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    probe=(runtime.get("mode")=="runtime_probe" and runtime.get("provider")=="kaggle"
        and runtime.get("python")=="discover" and manifest.get("recipe")=="training.linear_synthetic"
        and manifest.get("dependencies",{}).get("packages")==[])
    matches=(python_pin in {"stdlib","current-venv"} or
        (_target_python_matches(manifest,actual) if probe else _python_pin_matches(actual,python_pin,
            major_minor=runtime.get("provider")=="kaggle")))
    if not matches: raise RuntimeError("Unsupported pinned Python environment: expected "+str(python_pin)+", running "+actual)
    return manifest

def _assert_dependency_environment(manifest):
    packages=manifest["dependencies"].get("packages",[])
    if not packages:return
    import importlib.metadata
    for item in packages:
        try:installed=importlib.metadata.version(item["name"])
        except importlib.metadata.PackageNotFoundError as exc:raise RuntimeError(f"Pinned package is not installed: {item['name']}=={item['version']}; run the bundle INSTALL cell") from exc
        if installed!=item["version"]:raise RuntimeError(f"Pinned package version mismatch: {item['name']} {installed} (required {item['version']})")

def install_bundle_dependencies(bundle:Path, expected_manifest_sha256:str, environment_root:Path|None=None):
    manifest=verify_dependencies(bundle,expected_manifest_sha256);packages=manifest["dependencies"].get("packages",[])
    if not packages:return sys.executable
    lock_hash=hashlib.sha256(json.dumps(manifest["dependencies"],sort_keys=True,separators=(",",":")).encode()).hexdigest()
    root=Path(environment_root) if environment_root else Path(bundle)/".environment"
    environment=root/(manifest["run_id"]+"-"+lock_hash[:16]);python=environment/("Scripts/python.exe" if os.name=="nt" else "bin/python")
    if python.is_file():
        probe=subprocess.run([str(python),"-c","import importlib.metadata,json,sys; print(json.dumps({n:importlib.metadata.version(n) for n in sys.argv[1:]}))",*[item["name"] for item in packages]],capture_output=True,text=True,timeout=15)
        if probe.returncode==0:
            try:
                installed=json.loads(probe.stdout)
                if all(installed.get(item["name"])==item["version"] for item in packages):return str(python)
            except (ValueError,TypeError):pass
        shutil.rmtree(environment,ignore_errors=True)
    environment.mkdir(parents=True,exist_ok=True)
    venv.EnvBuilder(with_pip=True,clear=True).create(environment)
    requirements=root/(environment.name+".requirements.txt")
    requirements.write_text("\n".join(f"{item['name']}=={item['version']} --hash=sha256:{item['sha256']}" for item in packages)+"\n",encoding="utf-8")
    try:
        result=subprocess.run([str(python),"-m","pip","install","--disable-pip-version-check","--no-index","--find-links",str(Path(bundle)/"wheelhouse"),"--only-binary=:all:","--require-hashes","-r",str(requirements)],capture_output=True,text=True,timeout=900)
        if result.returncode:raise RuntimeError("Pinned offline dependency installation failed: "+" ".join(result.stderr.split())[-1200:])
        probe=subprocess.run([str(python),"-c","import importlib.metadata,json,sys; print(json.dumps({n:importlib.metadata.version(n) for n in sys.argv[1:]}))",*[item["name"] for item in packages]],capture_output=True,text=True,timeout=15)
        installed=json.loads(probe.stdout) if probe.returncode==0 else {}
        if any(installed.get(item["name"])!=item["version"] for item in packages):raise RuntimeError("Installed environment does not match the pinned dependency versions")
        return str(python)
    except BaseException:
        shutil.rmtree(environment,ignore_errors=True);raise
    finally:requirements.unlink(missing_ok=True)

def run_bundle_subprocess(bundle:Path, expected_manifest_sha256:str, python_executable:str|None=None, *, max_output_bytes:int|None=None):
    manifest=verify_dependencies(bundle,expected_manifest_sha256)
    python_executable=python_executable or install_bundle_dependencies(bundle,expected_manifest_sha256)
    execution_id=uuid.uuid4().hex
    env={key:os.environ[key] for key in ("PATH","SystemRoot","WINDIR","TEMP","TMP","SystemDrive") if key in os.environ}
    configured_cap=int(os.environ.get("AILAB_MAX_OUTPUT_BYTES",manifest["resource_limits"]["max_output_bytes"]))
    effective_cap=min(int(manifest["resource_limits"]["max_output_bytes"]),configured_cap)
    if max_output_bytes is not None:effective_cap=min(effective_cap,int(max_output_bytes))
    if effective_cap<1:raise ValueError("Output limit must be positive")
    env.update({"PYTHONPATH":str(Path(bundle)/"harness"),"PYTHONNOUSERSITE":"1","AILAB_EXPECTED_MANIFEST_SHA256":expected_manifest_sha256,"AILAB_EXECUTION_ID":execution_id,"AILAB_MAX_OUTPUT_BYTES":str(effective_cap)})
    timeout=int(manifest["resource_limits"]["timeout_seconds"])
    try:completed=subprocess.run([python_executable,"-m","agent_platform.execution.supervisor","--bundle",str(Path(bundle).resolve()),"--manifest-sha256",expected_manifest_sha256,"--execution-id",execution_id,"--max-output-bytes",str(effective_cap),"--timeout-seconds",str(timeout),"--python-executable",python_executable],cwd=bundle,env=env,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.STDOUT,timeout=timeout+10,start_new_session=(os.name!="nt"))
    except subprocess.TimeoutExpired as exc:raise RuntimeError("Bundle process exceeded its recorded time limit") from exc
    if completed.returncode:
        try:failure=json.loads((Path(bundle)/"output"/"completion.json").read_text(encoding="utf-8"))
        except (OSError,ValueError):failure={}
        detail=failure.get("error") if failure.get("execution_id")==execution_id and failure.get("manifest_sha256")==expected_manifest_sha256 else None
        raise RuntimeError(detail or "Pinned bundle process returned a nonzero exit status")
    return validate_result(Path(bundle)/"output"/"result.json",expected_manifest_sha256)

def _load_workload(bundle:Path):
    source_root=str((bundle/"source").resolve())
    if source_root not in sys.path:sys.path.insert(0,source_root)
    spec=importlib.util.spec_from_file_location("ailab_bundled_workload",bundle/"workload.py")
    if spec is None or spec.loader is None: raise RuntimeError("Cannot load pinned workload module")
    module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    if not callable(getattr(module,"preflight",None)) or not callable(getattr(module,"run",None)):
        raise ValueError("Workload must implement preflight(context) and run(context)")
    return module

def _verified_environment(manifest):
    """The device this run may truthfully claim, proven here and never assumed.

    A CPU pin is used as-is. A CUDA pin is refused unless this runtime really has a
    CUDA device, so a CPU machine can never silently produce a run that claims a GPU.
    """
    declared=manifest.get("resource_limits",{}).get("device","cpu")
    if declared=="cpu":
        return {"python":f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
                "device":"cpu","amp":"not applicable"}
    if declared!="cuda":
        raise ValueError("Pinned bundle declares an unsupported device")
    try:
        import torch
    except ImportError as exc:
        raise RuntimeError("The pinned bundle declares a CUDA device but this runtime has no CUDA-capable framework") from exc
    if not torch.cuda.is_available():
        raise RuntimeError("The pinned bundle declares a CUDA device but no CUDA device is available in this runtime")
    return {"python":f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "device":"cuda","amp":"not applicable"}

def _context(bundle,manifest,out_dir,resume_state=None):
    return {"config":manifest["config"],"input_dir":bundle/"input","output_dir":out_dir,"run_id":manifest["run_id"],
        "source_sha256":manifest["source"]["sha256"],"data_sha256":manifest["data_sha256"],
        "inputs":manifest["inputs"],"task_subtype":manifest["task_subtype"],"result_schema":manifest["result_schema"],
        "evaluation_sha256":manifest["evaluation_sha256"],"compatibility_sha256":manifest["compatibility_sha256"],"environment":_verified_environment(manifest),
        "resume_state":resume_state}

def _resume(bundle,manifest):
    record=manifest.get("resume_checkpoint")
    if record is None: return None
    path=(bundle/record["path"]).resolve()
    if bundle.resolve() not in path.parents or not path.is_file() or sha256(path.read_bytes())!=record["sha256"]:
        raise ValueError("Resume checkpoint failed its pinned hash/path check")
    state=json.loads(path.read_text(encoding="utf-8"))
    for key,expected in (("code_sha256",manifest["source"]["sha256"]),("data_sha256",manifest["data_sha256"]),("evaluation_sha256",manifest["evaluation_sha256"]),("compatibility_sha256",manifest["compatibility_sha256"])):
        if state.get(key)!=expected: raise ValueError("Resume checkpoint is incompatible with pinned "+key)
    runtime=manifest.get("target_runtime",{"provider":"local","python":manifest["dependencies"]["python"]})
    checkpoint_python=state.get("environment",{}).get("python")
    expected_python=runtime.get("python")
    runtime_matches=(_python_pin_matches(checkpoint_python,manifest["dependencies"]["python"])
        if runtime.get("provider")!="kaggle" else _target_python_matches(manifest,checkpoint_python))
    if not runtime_matches:
        raise ValueError("Resume checkpoint Python environment differs from its pinned runtime")
    return state

def validate_checkpoint_record(manifest,raw):
    """Structurally accept or refuse a checkpoint record required by a pinned task schema.

    This is structural checkpoint acceptance only: a well-formed record whose
    state hash and pinned source/data/evaluation/compatibility/runtime pins agree
    is accepted without any claim about the mathematical correctness of the
    generated model state.
    """
    if not isinstance(raw,(bytes,bytearray)):
        raise ValueError("Required checkpoint artifact is missing from the workload outputs")
    if len(raw)>MAX_CHECKPOINT_BYTES:raise ValueError("Training checkpoint exceeds the 20 MB local limit")
    try:record=json.loads(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError,ValueError) as exc:raise ValueError("Training checkpoint record is malformed") from exc
    state=record.get("state") if isinstance(record,dict) else None
    if not isinstance(state,dict):raise ValueError("Training checkpoint record is malformed")
    try:state_bytes=json.dumps(state,sort_keys=True,separators=(",",":"),allow_nan=False).encode("utf-8")
    except (TypeError,ValueError) as exc:raise ValueError("Training checkpoint state is not canonical JSON") from exc
    if sha256(state_bytes)!=record.get("sha256"):raise ValueError("Training checkpoint state hash is invalid")
    expected={"code_sha256":manifest["source"]["sha256"],"data_sha256":manifest["data_sha256"],
              "evaluation_sha256":manifest["evaluation_sha256"],"compatibility_sha256":manifest["compatibility_sha256"]}
    if any(state.get(key)!=digest for key,digest in expected.items()):
        raise ValueError("Training checkpoint differs from its pinned source, data or evaluation")
    environment=state.get("environment")
    checkpoint_python=environment.get("python") if isinstance(environment,dict) else None
    runtime=manifest.get("target_runtime") or {"provider":"local","python":manifest["dependencies"]["python"]}
    runtime_matches=(_python_pin_matches(checkpoint_python,manifest["dependencies"]["python"])
        if runtime.get("provider")!="kaggle" else _target_python_matches(manifest,checkpoint_python))
    if not runtime_matches:raise ValueError("Training checkpoint Python environment differs from its pinned runtime")
    steps=manifest.get("config",{}).get("steps");step=state.get("step")
    if type(step) is not int or step<1 or (type(steps) is int and step>steps):
        raise ValueError("Training checkpoint progress step must be a bounded integer")
    return state

def validate_checkpoint_records(manifest,records):
    """Require at least one declared checkpoint record and validate every one.

    A workload may keep a checkpoint history, so every checkpoint-labelled
    artifact is accepted or refused structurally: no single "last" record may
    stand in for an earlier one that was never structurally accepted.
    """
    if not records:raise ValueError("Required checkpoint artifact is missing from the workload outputs")
    for raw in records:validate_checkpoint_record(manifest,raw)

def _atomic_json(path:Path,value):
    path.parent.mkdir(parents=True,exist_ok=True);fd,tmp=tempfile.mkstemp(prefix=path.name,suffix=".tmp",dir=path.parent)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as f:json.dump(value,f,sort_keys=True,allow_nan=False);f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)

def execute_bundle(bundle:Path,expected_manifest_sha256:str,*,preflight=True,execution_id=None):
    begin=time.monotonic(); manifest=verify_dependencies(bundle,expected_manifest_sha256); _assert_dependency_environment(manifest); module=_load_workload(bundle)
    output=(bundle/"output").resolve()
    if output.parent!=bundle.resolve(): raise ValueError("Output path escaped bundle")
    output.mkdir(exist_ok=True)
    ctx=_context(bundle,manifest,output,_resume(bundle,manifest))
    pf_enabled=preflight and manifest["preflight"]["enabled"]
    if pf_enabled:
        # The exact bundled code and input are checked, but preflight writes only to a disposable scope.
        with tempfile.TemporaryDirectory(prefix="ailab-preflight-") as scratch:
            isolated=Path(scratch); inputs=isolated/"input"; shutil.copytree(bundle/"input",inputs)
            pf_ctx=_context(bundle,manifest,isolated/"output",None); pf_ctx["input_dir"]=inputs; pf_ctx["preflight"]=True
            pf=module.preflight(pf_ctx)
            if not isinstance(pf,dict) or pf.get("passed") is not True:
                raise RuntimeError("Preflight failed; main workload was not started")
        _atomic_json(output/"preflight.json",{"schema_version":1,"status":"PASSED","scope":manifest["preflight"]["scope"],"measurements":pf})
    result_payload=module.run(ctx)
    if not isinstance(result_payload,dict) or not isinstance(result_payload.get("measurements"),dict) or not isinstance(result_payload.get("artifacts"),list):
        raise ValueError("Workload result does not match the task output contract")
    duration=time.monotonic()-begin; task=manifest["notebook_type"]
    envelope={"schema_version":1,"workspace_id":manifest.get("workspace_id"),"experiment_id":manifest.get("experiment_id"),"run_id":manifest["run_id"],
        "logical_run_id":manifest.get("logical_run_id",manifest["run_id"]),"parent_run_id":manifest.get("parent_run_id"),"notebook_type":task,"task_kind":manifest["task_subtype"],
        "source_ref":manifest["source"]["sha256"],"data_ref":manifest["inputs"],"data_sha256":manifest["data_sha256"],"config_ref":manifest["config_sha256"],"evaluation_ref":manifest["evaluation_sha256"],"evaluation":manifest["evaluation"],"result_schema":manifest["result_schema"],
        "terminal_outcome":"SUCCEEDED","duration_seconds":duration,"environment":ctx["environment"],"artifacts":[],"measurements":result_payload["measurements"],
        "error":None,"preflight":"PASSED" if pf_enabled else "OFF","payload":result_payload.get("payload",{})}
    if manifest.get("research_proposal") is not None:
        # A training proposal measures its pinned registered metric; an ETC
        # proposal registers none. Neither ever carries an official score.
        envelope["execution_evidence"]={"source_executed":True,"runtime_verified":False,
            "measured_run_id":manifest["run_id"],"metrics_available":task=="TRAINING",
            "comparability":"UNVERIFIED","official_score":False}
    checkpoint_records=[]
    for item in result_payload["artifacts"]:
        rel=Path(item.get("path",""))
        if rel.is_absolute() or ".." in rel.parts: raise ValueError("Workload emitted an artifact path outside the bundle")
        file=(output/rel).resolve()
        if output not in file.parents or not file.is_file(): raise ValueError("Required workload output is missing")
        raw=file.read_bytes()
        envelope["artifacts"].append({**item,"path":"output/"+rel.as_posix(),"sha256":sha256(raw),"size_bytes":file.stat().st_size})
        if item.get("kind")=="checkpoint":checkpoint_records.append(raw)
    if not envelope["artifacts"]: raise ValueError("Workload must provide at least one verified output/report")
    if task=="TRAINING":
        metric=manifest["evaluation"].get("metric")
        value=envelope["measurements"].get(metric) if isinstance(metric,str) else None
        if type(value) not in (int,float) or not math.isfinite(value):raise ValueError("Training result is missing its registered finite metric: "+str(metric))
        registered=manifest["evaluation"].get("metrics",[metric])
        if not isinstance(registered,list) or not set(envelope["measurements"]).issubset(set(registered)):raise ValueError("Training result contains a metric outside its registered evaluation schema")
    if any(not isinstance(name,str) or type(value) not in (int,float) or not math.isfinite(value) for name,value in envelope["measurements"].items()):raise ValueError("Measurements must be finite JSON numbers, not booleans or text")
    if task=="ETC" and not envelope["measurements"]: envelope["measurement_note"]="ETC task has no registered metric; its pinned subtype output contract passed."
    if task=="ETC":
        _validate_etc_payload(envelope["payload"],manifest["result_schema"])
    evaluation=manifest["evaluation"]
    report=(f"# Local {task} result\n\n- Outcome: SUCCEEDED\n- Run: `{manifest['run_id']}`\n- Recipe: `{manifest['recipe']}`\n- Duration: {duration:.3f}s\n- Preflight: {envelope['preflight']}\n\n## Evaluation scope\n\n"+
            "\n".join(f"- {key}: {value}" for key,value in evaluation.items())+"\n\n## Measurements\n\n"+
            ("\n".join(f"- {k}: {v}" for k,v in envelope["measurements"].items()) if envelope["measurements"] else "No metric registered for this ETC task.")+"\n")
    if envelope.get("execution_evidence"):
        evidence=envelope["execution_evidence"]
        report+=("\n## Proposal execution evidence\n\n"
                 f"- Source executed: {evidence['source_executed']}\n"
                 f"- Runtime and output contract verified: {evidence['runtime_verified']}\n"
                 f"- Execution run: `{evidence['measured_run_id']}`\n"
                 f"- Metrics available: {evidence['metrics_available']}\n"
                 f"- Comparability: {evidence['comparability']}\n"
                 f"- Official score: {evidence['official_score']}\n")
    (output/"report.md").write_text(report,encoding="utf-8")
    for rel,kind in (("notebook.ipynb","notebook"),("workload.py","source"),("config.json","config"),("manifest.json","manifest"),("report.md","report")):
        file=bundle/rel if rel!="report.md" else output/rel
        envelope["artifacts"].append({"kind":kind,"path":("output/" if rel=="report.md" else "")+rel,"sha256":sha256(file.read_bytes()),"size_bytes":file.stat().st_size})
    for item in manifest.get("source_files",[]):
        file=bundle/item["path"]
        envelope["artifacts"].append({"kind":"source-module","path":item["path"],"sha256":sha256(file.read_bytes()),"size_bytes":file.stat().st_size})
    required_artifacts=manifest["result_schema"].get("required_artifact_kinds",[])
    if not set(required_artifacts).issubset({item["kind"] for item in envelope["artifacts"]}):raise ValueError("Workload outputs do not satisfy the declared artifact result schema")
    if manifest["result_schema"].get("checkpoint_validation")==CHECKPOINT_VALIDATION_STRUCTURED:
        # Enforced before any success result exists, so a malformed or forged
        # checkpoint can never be recorded as a successful proposal run.
        validate_checkpoint_records(manifest,checkpoint_records)
    _atomic_json(output/"result.json",envelope)
    validate_result(output/"result.json",expected_manifest_sha256,allow_pending_proposal=True)
    if envelope.get("execution_evidence"):
        envelope["execution_evidence"]["runtime_verified"]=True
        report=report.replace("- Runtime and output contract verified: False", "- Runtime and output contract verified: True")
        (output/"report.md").write_text(report,encoding="utf-8")
        report_artifact=next(item for item in envelope["artifacts"] if item.get("kind")=="report" and item.get("path")=="output/report.md")
        report_artifact.update({"sha256":sha256((output/"report.md").read_bytes()),"size_bytes":(output/"report.md").stat().st_size})
        _atomic_json(output/"result.json",envelope)
        validate_result(output/"result.json",expected_manifest_sha256)
    print(f"bundle verified: {manifest['run_id']} / {manifest['recipe']}",flush=True)
    print(f"preflight {envelope['preflight']}; result {envelope['terminal_outcome']}",flush=True)
    if execution_id:_atomic_json(output/"completion.json",{"schema_version":1,"execution_id":execution_id,"manifest_sha256":expected_manifest_sha256,"run_id":manifest["run_id"],"outcome":"SUCCEEDED","result_sha256":sha256((output/"result.json").read_bytes()),"finished_epoch":time.time()})
    return envelope

def validate_result(path:Path,expected_manifest_sha256:str,*,allow_pending_proposal=False):
    path=path.resolve(); output=path.parent.resolve(); bundle=output.parent
    # Collection can run on the coordinator after a remote Kaggle execution;
    # validate immutable bundle/output evidence without requiring the local
    # interpreter to equal the pinned target runtime.
    manifest=load_verified(bundle,expected_manifest_sha256)
    result=json.loads(path.read_text(encoding="utf-8"))
    required={"schema_version","workspace_id","experiment_id","run_id","logical_run_id","notebook_type","task_kind","source_ref","data_ref","data_sha256","config_ref","evaluation_ref","evaluation","result_schema","terminal_outcome","duration_seconds","artifacts","measurements","error","preflight","payload"}
    if not required.issubset(result) or result.get("schema_version")!=1 or result.get("terminal_outcome")!="SUCCEEDED": raise ValueError("Result envelope schema/outcome is invalid")
    environment=result.get("environment")
    target=manifest.get("target_runtime")
    if target is None and manifest.get("provider","local")=="local" and environment is None:
        # M2 local bundles predate target_runtime and result.environment. Preserve
        # their immutable local evidence without inventing a historical runtime.
        pass
    else:
        if target is None:
            target={"provider":"local","python":manifest["dependencies"].get("python")}
        actual_python=environment.get("python") if isinstance(environment,dict) else None
        target_python=target.get("python") if isinstance(target,dict) else None
        if not isinstance(actual_python,str) or not isinstance(target_python,str):raise ValueError("Result does not report its actual execution Python runtime")
        runtime_matches=_target_python_matches(manifest,actual_python)
        if not runtime_matches:raise ValueError("Result execution Python runtime differs from the immutable target runtime pin")
    if result.get("run_id")!=manifest["run_id"] or result.get("workspace_id")!=manifest.get("workspace_id") or result.get("experiment_id")!=manifest.get("experiment_id"):
        raise ValueError("Result envelope identifies a different run/workspace/experiment")
    if result.get("notebook_type")!=manifest["notebook_type"] or result.get("task_kind")!=manifest["task_subtype"] or result.get("source_ref")!=manifest["source"]["sha256"] or result.get("config_ref")!=manifest["config_sha256"] or result.get("evaluation_ref")!=manifest["evaluation_sha256"] or result.get("data_ref")!=manifest["inputs"] or result.get("data_sha256")!=manifest["data_sha256"]:
        raise ValueError("Result source/config/input/evaluation contract does not match the pinned bundle")
    if result.get("evaluation")!=manifest["evaluation"] or result.get("result_schema")!=manifest["result_schema"]:raise ValueError("Result evaluation schema/scope does not match its pinned contract")
    if manifest.get("research_proposal") is not None:
        evidence=result.get("execution_evidence")
        proposal_metrics_available=manifest["notebook_type"]=="TRAINING"
        if (not isinstance(evidence,dict) or evidence.get("source_executed") is not True
                or evidence.get("measured_run_id")!=manifest["run_id"]
                or evidence.get("metrics_available") is not proposal_metrics_available
                or evidence.get("comparability")!="UNVERIFIED"
                or evidence.get("official_score") is not False
                or evidence.get("runtime_verified") not in {True,False}
                or (not allow_pending_proposal and evidence.get("runtime_verified") is not True)):
            raise ValueError("Research proposal execution evidence is missing or inconsistent")
    if not isinstance(result.get("duration_seconds"),(int,float)) or not math.isfinite(result["duration_seconds"]) or result["duration_seconds"]<0: raise ValueError("Result duration is invalid")
    if not isinstance(result.get("measurements"),dict): raise ValueError("Result measurements are malformed")
    if manifest["notebook_type"]=="TRAINING":
        metric=manifest["evaluation"].get("metric")
        if not isinstance(metric,str) or type(result["measurements"].get(metric)) not in (int,float) or not math.isfinite(result["measurements"][metric]): raise ValueError("Training result is missing its finite registered metric")
        registered=manifest["evaluation"].get("metrics",[metric])
        if not isinstance(registered,list) or not set(result["measurements"]).issubset(set(registered)):raise ValueError("Training result contains a metric outside its registered evaluation schema")
    elif result["measurements"]: raise ValueError("ETC recipe is not permitted to invent a registered metric")
    else:_validate_etc_payload(result["payload"],manifest["result_schema"])
    if any(not isinstance(name,str) or type(value) not in (int,float) or not math.isfinite(value) for name,value in result["measurements"].items()):raise ValueError("Measurements must be finite JSON numbers, not booleans or text")
    if manifest["preflight"]["enabled"]:
        preflight=json.loads((output/"preflight.json").read_text(encoding="utf-8"))
        if preflight.get("schema_version")!=1 or preflight.get("status")!="PASSED" or result.get("preflight")!="PASSED": raise ValueError("Failed or missing preflight cannot produce success")
    checkpoint_records=[]
    for art in result.get("artifacts",[]):
        rel=Path(art["path"])
        if rel.is_absolute() or ".." in rel.parts: raise ValueError("Result artifact path traversal rejected")
        file=(output.parent/rel).resolve()
        if output.parent not in file.parents or not file.is_file() or file.stat().st_size>100_000_000 or file.stat().st_size!=art.get("size_bytes") or sha256(file.read_bytes())!=art.get("sha256"):
            raise ValueError("Result artifact failed path/existence/hash validation")
        if art.get("kind")=="checkpoint":checkpoint_records.append(file.read_bytes())
    if sum(a.get("size_bytes",0) for a in result.get("artifacts",[]))>500_000_000:raise ValueError("Result artifacts exceed the 500 MB bundle limit")
    kinds={a.get("kind") for a in result.get("artifacts",[])}
    if not {"notebook","source","config","manifest","report"}.issubset(kinds): raise ValueError("Result is missing pinned source/notebook/config/manifest/report evidence")
    if not set(manifest["result_schema"].get("required_artifact_kinds",[])).issubset(kinds):raise ValueError("Result is missing an artifact required by its declared task schema")
    if manifest["result_schema"].get("checkpoint_validation")==CHECKPOINT_VALIDATION_STRUCTURED:
        # Collection re-runs this, so success output is not accepted while a
        # required checkpoint record is malformed or forged.
        validate_checkpoint_records(manifest,checkpoint_records)
    return result

def _validate_etc_payload(payload,schema):
    if not isinstance(payload,dict):raise ValueError("ETC payload does not satisfy its pinned subtype contract")
    required=schema.get("required_payload_fields")
    types=schema.get("required_payload_types")
    if not isinstance(required,list) or not isinstance(types,dict) or not set(required).issubset(payload) or not set(required).issubset(types):
        raise ValueError("ETC payload does not satisfy its pinned subtype contract")
    for name in required:
        value=payload[name];kind=types[name]
        if kind=="integer":valid=type(value) is int and value>=0
        elif kind=="number":valid=type(value) in (int,float) and math.isfinite(value)
        elif kind=="boolean":valid=type(value) is bool
        elif kind=="string":valid=isinstance(value,str) and bool(value.strip())
        elif kind=="object":valid=isinstance(value,dict)
        elif kind=="array":valid=isinstance(value,list)
        else:valid=False
        if not valid:raise ValueError(f"ETC payload field {name!r} must match its pinned {kind} type contract")

class _BoundedTextWriter:
    def __init__(self,stream,limit):self.stream=stream;self.limit=limit;self.written=0;self.truncated=False
    @property
    def encoding(self):return self.stream.encoding
    def write(self,text):
        if not isinstance(text,str):text=str(text)
        raw=text.encode("utf-8",errors="replace");remaining=max(0,self.limit-self.written)
        if remaining:
            self.stream.write(raw[:remaining].decode("utf-8",errors="ignore"));self.stream.flush();self.written+=min(remaining,len(raw))
        if len(raw)>remaining and not self.truncated and self.written<self.limit:
            marker=b"\n[output capped]\n"[:self.limit-self.written];self.stream.write(marker.decode("ascii"));self.stream.flush();self.written+=len(marker);self.truncated=True
        return len(text)
    def flush(self):self.stream.flush()
    def isatty(self):return False

def main():
    import argparse
    parser=argparse.ArgumentParser(); parser.add_argument("--bundle",required=True); parser.add_argument("--manifest-sha256",required=True); parser.add_argument("--execution-id")
    args=parser.parse_args();sys.stdout=_BoundedTextWriter(sys.stdout,8_000_000);sys.stderr=sys.stdout
    bundle=Path(args.bundle).resolve();output=bundle/"output"
    try:
        result=execute_bundle(bundle,args.manifest_sha256,execution_id=args.execution_id)
        print(json.dumps({"outcome":result["terminal_outcome"],"run_id":result["run_id"]},sort_keys=True),flush=True)
    except BaseException as exc:
        # A known nonzero result is evidence, not an ambiguous disappearance.
        # Keep the receipt bound to the persisted execution identity and omit
        # traceback/environment details from the durable record.
        output.mkdir(parents=True,exist_ok=True)
        message=" ".join(str(exc).split())[:1000] or type(exc).__name__
        _atomic_json(output/"completion.json",{"schema_version":1,"execution_id":args.execution_id,
            "manifest_sha256":args.manifest_sha256,"outcome":"FAILED","error":message,"finished_epoch":time.time()})
        print(f"execution failed: {message}",file=sys.stderr,flush=True)
        raise

if __name__=="__main__": main()
