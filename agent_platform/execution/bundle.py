"""Snapshot, hash and render an immutable runnable workload bundle."""
from __future__ import annotations
import hashlib, json, re, shutil, sys
from pathlib import Path

RECIPES = {
    "training.linear_synthetic": ("agent_platform/workloads/training_linear.py", "TRAINING"),
    "etc.processing_csv": ("agent_platform/workloads/etc_processing.py", "ETC"),
}
_SAFE_ID = re.compile(r"run_[a-f0-9]{32}$")
_PACKAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+!-]{0,127}$")
_RECIPE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
# Frozen proposal identity pins. A resumed proposal must carry the identical
# block so a later edit of the live proposal directory cannot change it.
_PROPOSAL_PINS = ("request_id", "context_sha256", "diff_sha256", "source_sha256", "data_sha256")
# Opt-in structural checkpoint acceptance for a proposal-declared Training
# result schema. The requirement is pinned in the manifest and enforced by
# execution/runner.py; built-in declared workloads do not opt in.
CHECKPOINT_VALIDATION_STRUCTURED = "structured-record-v1"

def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

def _protected_cell(run_id, name, source):
    return {"cell_type":"code","execution_count":None,"id":f"{run_id}-{name.lower()}",
        "metadata":{"tags":["protected",name.lower()],"sha256":sha256(source.encode())},"outputs":[],"source":source.splitlines(True)}

def render_notebook(run_id, config, manifest_hash):
    config_json=json.dumps(config,sort_keys=True,separators=(",",":"))
    sources={
        "CONFIG":f"import json, os, sys\nfrom pathlib import Path\nBUNDLE_PATH = Path(os.environ.get('AILAB_BUNDLE_PATH', Path.cwd())).resolve()\nEXPECTED_MANIFEST_SHA256 = {manifest_hash!r}\nCONFIG = json.loads({config_json!r})\nsys.path.insert(0, str(BUNDLE_PATH / 'harness'))\n",
        "INSTALL":"from agent_platform.execution.runner import verify_dependencies, install_bundle_dependencies\nverify_dependencies(BUNDLE_PATH, EXPECTED_MANIFEST_SHA256)\nBUNDLE_PYTHON = install_bundle_dependencies(BUNDLE_PATH, EXPECTED_MANIFEST_SHA256)\n",
        "RUN":"from agent_platform.execution.runner import run_bundle_subprocess\nRESULT = run_bundle_subprocess(BUNDLE_PATH, EXPECTED_MANIFEST_SHA256, BUNDLE_PYTHON)\n",
        "RESULT":"from agent_platform.execution.runner import validate_result\nRESULT = validate_result(BUNDLE_PATH / 'output' / 'result.json', EXPECTED_MANIFEST_SHA256)\nprint('Validated result:', RESULT['terminal_outcome'])\n",
    }
    return {"cells":[_protected_cell(run_id,name,source) for name,source in sources.items()],
        "metadata":{"ailab_manifest_sha256":manifest_hash,"kernelspec":{"display_name":"Python 3","language":"python","name":"python3"}},"nbformat":4,"nbformat_minor":5}

def protected_harness():
    return ("from pathlib import Path\nimport os, sys\n"
            "bundle=Path(__file__).resolve().parent\nsys.path.insert(0,str(bundle/'harness'))\n"
            "from agent_platform.execution.runner import run_bundle_subprocess\n"
            "expected=os.environ['AILAB_EXPECTED_MANIFEST_SHA256']\n"
            "run_bundle_subprocess(bundle, expected)\n")

def verify_notebook(notebook):
    if notebook.get("nbformat")!=4 or len(notebook.get("cells",[]))!=4: raise ValueError("Notebook protected cell structure is invalid")
    for i,(cell,name) in enumerate(zip(notebook["cells"],("config","install","run","result"))):
        source="".join(cell.get("source",[]))
        if cell.get("id","").rsplit("-",1)[-1]!=name or name not in cell.get("metadata",{}).get("tags",[]) or sha256(source.encode())!=cell.get("metadata",{}).get("sha256"):
            raise ValueError(f"Protected {name.upper()} notebook cell was modified")

def _safe_project_file(project_root, relative, expected_prefix):
    root=project_root.resolve(); path=(root/relative).resolve()
    allowed=(root/expected_prefix).resolve()
    if path==allowed or allowed not in path.parents or not path.is_file(): raise ValueError("Declared bundle file is missing or outside its allowed project area")
    return path

def create_bundle(root:Path,run_id:str,spec:dict,*,project_root:Path|None=None,
                  proposal_source:bytes|None=None,proposal_dataset:bytes|None=None,
                  proposal_helpers:dict[str,bytes]|None=None):
    if not _SAFE_ID.fullmatch(run_id): raise ValueError("Invalid run ID")
    recipe=spec.get("recipe","")
    if not isinstance(recipe,str) or not _RECIPE.fullmatch(recipe): raise ValueError("Recipe must be a short declared identifier")
    project_root=(project_root or Path.cwd()).resolve()
    resume_root=None;resume_manifest=None
    if spec.get("resume_bundle_ref"):
        resume_root=Path(spec["resume_bundle_ref"]).resolve()
        resume_manifest=load_verified(resume_root,spec.get("resume_manifest_sha256",""))
        if resume_manifest.get("run_id")!=spec.get("parent_run_id"):
            raise ValueError("Resume bundle does not belong to the declared parent run")
    default=RECIPES.get(recipe)
    default_source=default[0] if default else None
    default_subtype="Training" if recipe.startswith("training.") else ("Processing" if recipe=="etc.processing_csv" else "Other")
    task_subtype=spec.get("task_subtype", default_subtype)
    notebook_type=default[1] if default else ("TRAINING" if task_subtype=="Training" else "ETC")
    proposal=spec.get("research_proposal")
    module_contract=spec.get("module_contract") if isinstance(spec.get("module_contract"),dict) else None
    declared_source=spec.get("source_path",default_source)
    if not isinstance(declared_source,str) or not declared_source.endswith(".py"):
        raise ValueError("Declared workload must be a Python module under agent_platform/workloads")
    if proposal is not None:
        request_id=proposal.get("request_id") if isinstance(proposal,dict) else None
        # Only the two explicitly supported proposal contracts may carry saved
        # proposal source. A resumed proposal derives every pin from the frozen
        # parent bundle instead of the live proposal directory.
        proposal_contract=((recipe=="etc.processing_csv" and notebook_type=="ETC")
                           or (recipe=="training.linear_synthetic" and notebook_type=="TRAINING")
                           or (module_contract is not None
                               and module_contract.get("recipe")==recipe
                               and module_contract.get("task_kind")==(
                                   "TRAINING" if notebook_type=="TRAINING" else "Processing")))
        if ((proposal_source is None and resume_root is None) or not isinstance(request_id,str)
                or not re.fullmatch(r"req_[a-f0-9]{32}",request_id)
                or not proposal_contract
                or declared_source!=f"research-proposals/{request_id}/workload.py"):
            raise ValueError("Research proposal bundle source is invalid or missing")
        source_path=None
        if resume_root:
            if module_contract is not None:
                raise ValueError("Custom module proposals cannot be resumed in this MVP")
            frozen=resume_manifest.get("research_proposal")
            if (not isinstance(frozen,dict) or any(key not in frozen for key in _PROPOSAL_PINS)
                    or any(proposal.get(key)!=frozen.get(key) for key in _PROPOSAL_PINS)
                    or spec.get("source_sha256")!=resume_manifest["source"]["sha256"]
                    or spec.get("source_files")!=[]):
                raise ValueError("Resumed proposal does not match its frozen parent proposal")
            source=(resume_root/"workload.py").read_bytes()
        else:
            source=proposal_source
            if (not isinstance(proposal.get("diff_sha256"),str)
                    or not re.fullmatch(r"[a-f0-9]{64}",proposal["diff_sha256"])
                    or proposal.get("source_sha256")!=sha256(source)
                    or spec.get("source_sha256")!=proposal.get("source_sha256")):
                raise ValueError("Research proposal source/diff pin is inconsistent")
    else:
        if proposal_source is not None:
            raise ValueError("Proposal source bytes require an explicit research proposal pin")
        source_path=None if resume_root else _safe_project_file(project_root,declared_source,"agent_platform/workloads")
        source=(resume_root/"workload.py").read_bytes() if resume_root else source_path.read_bytes()
    if resume_manifest:declared_source=resume_manifest["source"]["path"]
    if len(source)>5_000_000:raise ValueError("Workload module exceeds the 5 MB source limit")
    if recipe=="training.linear_synthetic" and spec.get("data_path"):raise ValueError("The built-in linear example only accepts its explicitly synthetic data")
    if spec.get("source_sha256") and sha256(source)!=spec["source_sha256"]:
        raise ValueError("Declared workload changed after its immutable run intent was created")
    declared_modules=spec.get("source_files",[])
    if not isinstance(declared_modules,list) or any(not isinstance(item,str) or not item.endswith(".py") for item in declared_modules):
        raise ValueError("Additional pinned source_files must be Python paths under agent_platform/workloads")
    source_payloads={};source_records=[]
    if proposal is not None and module_contract is not None:
        # Declared custom helpers travel with the saved proposal itself. Every byte
        # is re-hashed here against the immutable run intent before it is bundled.
        expected_helpers={name for name in module_contract["editable_files"] if name!="workload.py"}
        helpers={name:bytes(content) for name,content in (proposal_helpers or {}).items()}
        if set(helpers)!=expected_helpers:
            raise ValueError("Proposal helper modules do not match the declared editable files")
        for relative in sorted(helpers):
            content=helpers[relative]
            if (not relative.startswith("source/") or not relative.endswith(".py") or "\\" in relative
                    or len(content)>module_contract["max_file_bytes"]
                    or spec.get("source_hashes",{}).get(relative)!=sha256(content)):
                raise ValueError("Declared proposal helper module changed or is outside its declared contract")
            source_payloads[relative]=content
            source_records.append({"path":relative,"source_path":relative,
                                   "sha256":sha256(content),"size_bytes":len(content)})
    elif proposal_helpers:
        raise ValueError("Proposal helper modules require a declared module contract")
    for relative in sorted(set(declared_modules)):
        if resume_root:
            old=next((item for item in resume_manifest.get("source_files",[]) if item.get("source_path")==relative),None)
            if old is None:raise ValueError("Resume bundle is missing a declared helper module")
            bundled=old["path"];content=(resume_root/bundled).read_bytes();source_path_text=old["source_path"]
        else:
            path=_safe_project_file(project_root,relative,"agent_platform/workloads")
            content=path.read_bytes();bundled="source/"+path.relative_to((project_root/"agent_platform"/"workloads").resolve()).as_posix();source_path_text=relative
        if len(content)>5_000_000:raise ValueError("Pinned helper module exceeds the 5 MB source limit")
        if spec.get("source_hashes",{}).get(relative) not in (None,sha256(content)):
            raise ValueError("Declared workload module changed after its immutable run intent was created")
        source_payloads[bundled]=content;source_records.append({"path":bundled,"source_path":source_path_text,"sha256":sha256(content),"size_bytes":len(content)})
    config=spec.get("config",{})
    config_bytes=json.dumps(config,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
    eval_spec=spec.get("evaluation",{})
    eval_bytes=json.dumps(eval_spec,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
    if len(config_bytes)>1_000_000 or len(eval_bytes)>1_000_000:raise ValueError("Pinned config/evaluation contract exceeds the 1 MB limit")
    inputs=spec.get("inputs",{})
    input_files=[]
    input_payloads={}
    data=None
    if recipe=="etc.processing_csv" and proposal is None:
        data=b"value\n"+b"".join(f"{i}\n".encode() for i in range(1,101))
        input_files=[{"path":"input/samples.csv","sha256":sha256(data),"size_bytes":len(data)}]
        input_payloads["input/samples.csv"]=data
    if spec.get("data_path"):
        if proposal is not None:
            if proposal_dataset is None:
                raise ValueError("Research proposal bundle is missing its pinned dataset bytes")
            name=Path(spec["data_path"]).name
            if not name or name in {".",".."} or "\\" in name:
                raise ValueError("Research proposal dataset reference is invalid")
            data=proposal_dataset;input_path="input/"+name;source_path_ref=spec["data_path"]
        elif resume_root:
            old=next((item for item in resume_manifest["inputs"]["files"] if item.get("source_path")==spec["data_path"]),None)
            if old is None:raise ValueError("Resume bundle is missing the declared pinned dataset")
            data=(resume_root/old["path"]).read_bytes();input_path=old["path"];source_path_ref=old["source_path"]
        else:
            data_path=_safe_project_file(project_root,spec["data_path"],"agent_platform/data")
            data=data_path.read_bytes();input_path="input/"+data_path.name;source_path_ref=spec["data_path"]
        if spec.get("data_path_sha256") not in (None,sha256(data)):raise ValueError("Declared input changed after its immutable run intent was created")
        if len(data)>100_000_000: raise ValueError("Dataset exceeds the 100 MB local bundle limit")
        input_files=[{"path":input_path,"source_path":source_path_ref,"sha256":sha256(data),"size_bytes":len(data)}]
        input_payloads[input_path]=data
    # Data comparability follows the actual pinned inputs and their declared
    # interpretation. Baseline metadata and workload/config variants are
    # recorded separately; changing them must not mislabel identical data.
    data_identity={"inputs":input_files,"declared":spec.get("data_spec",inputs)}
    data_sha=sha256(json.dumps(data_identity,sort_keys=True,separators=(",",":"),allow_nan=False).encode())
    harness_sources={"agent_platform/__init__.py":b"", "agent_platform/execution/__init__.py":b"",
        "agent_platform/execution/bundle.py":(project_root/"agent_platform"/"execution"/"bundle.py").read_bytes(),
        "agent_platform/execution/runner.py":(project_root/"agent_platform"/"execution"/"runner.py").read_bytes(),
        "agent_platform/execution/supervisor.py":(project_root/"agent_platform"/"execution"/"supervisor.py").read_bytes()}
    if resume_root:
        harness_sources={item["path"][len("harness/"):]: (resume_root/item["path"]).read_bytes()
                         for item in resume_manifest.get("harness_files",[])}
    dependency_records=[];dependency_payloads={}
    requested_dependencies=spec.get("dependencies",[])
    if not isinstance(requested_dependencies,list):raise ValueError("Dependencies must be a list of hash-pinned local wheels")
    for dependency in requested_dependencies:
        if not isinstance(dependency,dict) or not all(key in dependency for key in ("name","version","wheel_path","sha256")):
            raise ValueError("Each dependency requires name, version, wheel_path and sha256")
        name,version=dependency["name"],dependency["version"]
        if not isinstance(name,str) or not _PACKAGE.fullmatch(name) or not isinstance(version,str) or not _VERSION.fullmatch(version):
            raise ValueError("Dependency name/version is invalid")
        if resume_root:
            old=next((item for item in resume_manifest["dependencies"]["packages"] if item["name"].lower()==name.lower() and item["version"]==version),None)
            if old is None:raise ValueError("Resume bundle is missing a pinned dependency wheel")
            wheel=(resume_root/old["path"]).read_bytes();digest=sha256(wheel);wheel_name=Path(old["path"]).name
        else:
            wheel_path=_safe_project_file(project_root,dependency["wheel_path"],"agent_platform/wheelhouse")
            wheel=wheel_path.read_bytes();digest=sha256(wheel);wheel_name=wheel_path.name
        if len(wheel)>100_000_000 or Path(wheel_name).suffix.lower()!=".whl" or digest!=dependency["sha256"]:raise ValueError("Dependency wheel exceeds its limit or is not a matching pinned local wheel")
        relative="wheelhouse/"+wheel_name
        dependency_records.append({"name":name,"version":version,"path":relative,"sha256":digest,"size_bytes":len(wheel)})
        dependency_payloads[relative]=wheel
    result_schema=spec.get("result_schema")
    if result_schema is None:
        result_schema=({"kind":"registered-training-metric","metric":eval_spec.get("metric"),"version":eval_spec.get("version"),"direction":eval_spec.get("direction")}
                       if notebook_type=="TRAINING" else {"kind":"etc-task-output","task_subtype":task_subtype,"required_artifact_kinds":{
                           "EDA":["summary","report"],"Processing":["dataset","summary","report"],"Testing":["test-results","report"],"Other":["task-output","report"]}.get(task_subtype,[]),
                           "required_payload_fields":{"EDA":["rows","minimum","maximum","mean"],"Processing":["rows","synthetic"],"Testing":["checks_passed","checks_failed"],"Other":["description"]}.get(task_subtype,[]),
                           "required_payload_types":{"EDA":{"rows":"integer","minimum":"number","maximum":"number","mean":"number"},"Processing":{"rows":"integer","synthetic":"boolean"},"Testing":{"checks_passed":"integer","checks_failed":"integer"},"Other":{"description":"string"}}.get(task_subtype,{}),"metrics_allowed":False})
    if not isinstance(result_schema,dict):raise ValueError("Result schema must be a declared object")
    timeout=int(spec.get("timeout_seconds",1800));max_output_bytes=int(spec.get("max_output_bytes",8_000_000))
    if not 1<=timeout<=1800:raise ValueError("Local CPU run timeout must be between 1 and 1800 seconds")
    if not 4096<=max_output_bytes<=8_000_000:raise ValueError("Local raw output limit must be between 4 KB and 8 MB")
    if notebook_type=="TRAINING":
        if result_schema.get("kind")!="registered-training-metric" or result_schema.get("metric")!=eval_spec.get("metric") or result_schema.get("version")!=eval_spec.get("version") or result_schema.get("direction")!=eval_spec.get("direction"):
            raise ValueError("Training result schema must match its pinned metric/version/direction")
        if result_schema.get("checkpoint_validation") not in (None,CHECKPOINT_VALIDATION_STRUCTURED):
            raise ValueError("Training result schema declares an unsupported checkpoint validation requirement")
    elif result_schema.get("kind")!="etc-task-output" or result_schema.get("task_subtype")!=task_subtype or result_schema.get("metrics_allowed") is not False or not isinstance(result_schema.get("required_artifact_kinds"),list) or not result_schema["required_artifact_kinds"] or not isinstance(result_schema.get("required_payload_fields"),list) or not result_schema["required_payload_fields"]:
        raise ValueError("ETC result schema must declare this subtype's required payload/artifacts and prohibit invented metrics")
    elif (not isinstance(result_schema.get("required_payload_types"),dict)
          or not set(result_schema["required_payload_fields"]).issubset(result_schema["required_payload_types"])
          or any(value not in {"integer","number","boolean","string","object","array"} for value in result_schema["required_payload_types"].values())):
        raise ValueError("ETC result schema must pin a supported scalar/container type for every required payload field")
    provider=spec.get("provider","local")
    local_python=f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    target_runtime=spec.get("target_runtime")
    if target_runtime is None:
        if provider!="local":raise ValueError("Remote bundles require a pinned target_runtime before packaging")
        target_runtime={"provider":"local","python":local_python}
    runtime_probe=(provider=="kaggle" and target_runtime is not None
        and target_runtime.get("python")=="discover" and target_runtime.get("mode")=="runtime_probe"
        and recipe=="training.linear_synthetic") if isinstance(target_runtime,dict) else False
    if runtime_probe:
        if (declared_source!="agent_platform/workloads/training_linear.py" or resume_root
                or declared_modules or spec.get("data_path") or input_files
                or dependency_records or spec.get("resume_state") is not None
                or spec.get("parent_run_id") is not None or task_subtype!="Training"
                or notebook_type!="TRAINING" or config.get("step_delay_seconds",0)!=0
                or set(config)-{"steps","seed","learning_rate"}
                or type(config.get("steps")) is not int or not 1<=config["steps"]<=20
                or type(config.get("seed")) is not int or not 0<=config["seed"]<=2_147_483_647
                or timeout>60 or max_output_bytes>1_000_000 or spec.get("preflight",True) is not True):
            raise ValueError("Runtime discovery is limited to the pinned built-in synthetic CPU recipe, no dependencies/inputs/resume, at most 20 steps, 60 seconds, and 1 MB output")
    if (not isinstance(target_runtime,dict) or target_runtime.get("provider")!=provider
            or not isinstance(target_runtime.get("python"),str)
            or not (re.fullmatch(r"\d{1,2}\.\d{1,2}(?:\.\d{1,3})?",target_runtime["python"]) or runtime_probe)):
        raise ValueError("target_runtime must pin a supported provider and Python version before packaging")
    if "mode" in target_runtime and not runtime_probe:
        raise ValueError("Only the built-in synthetic CPU runtime diagnostic may use discovery mode")
    if provider=="local" and target_runtime["python"]!=local_python:
        raise ValueError("Local bundles must pin the exact coordinator Python patch version")
    # The device is part of the frozen manifest, never a runtime hope: a bundle is
    # packaged for exactly one device and the runner refuses to run it anywhere else.
    declared_device=spec.get("device","cpu")
    if declared_device not in {"cpu","cuda"}:
        raise ValueError("A pinned bundle declares only a cpu or cuda device")
    manifest={"schema_version":1,"run_id":run_id,"logical_run_id":spec.get("logical_run_id") or spec.get("parent_run_id") or run_id,"workspace_id":spec.get("workspace_id"),"experiment_id":spec.get("experiment_id"),
        "recipe":recipe,"notebook_type":notebook_type,"task_subtype":task_subtype,
        "target_runtime":target_runtime,
        "source":{"path":declared_source,"sha256":sha256(source)},"config":json.loads(config_bytes),"config_sha256":sha256(config_bytes),
        "source_files":source_records,
        "baseline":spec.get("baseline",{}),"baseline_sha256":sha256(json.dumps(spec.get("baseline",{}),sort_keys=True,separators=(",",":"),allow_nan=False).encode()),"data_sha256":data_sha,"inputs":{"kind":"file" if spec.get("data_path") else "synthetic","label":spec.get("data_path") or "deterministic synthetic CPU sample","files":input_files,"declared":spec.get("data_spec",inputs)},
        "evaluation":json.loads(eval_bytes),"evaluation_sha256":sha256(eval_bytes),"result_schema":result_schema,
        "dependencies":{"lock_version":1,"python":f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}","packages":sorted(dependency_records,key=lambda item:item["name"].lower())},
        "harness_files":[{"path":"harness/"+path,"sha256":sha256(content)} for path,content in sorted(harness_sources.items())],
        "resource_limits":{"device":declared_device,"timeout_seconds":timeout,"max_output_bytes":max_output_bytes},
        "preflight":{"enabled":bool(spec.get("preflight",True)),"scope":(
            module_contract["preflight"]["scope"] if module_contract is not None
            else "5 training steps or 3-row ETC check")}}
    # The policy document an approved attempt was authorized under is frozen with the
    # bundle, so an allowance edited while the attempt was queued cannot retarget it.
    pinned_custom_policy=spec.get("custom_policy_sha256")
    if pinned_custom_policy is not None:
        if not isinstance(pinned_custom_policy,str) or re.fullmatch(r"[a-f0-9]{64}",pinned_custom_policy) is None:
            raise ValueError("A custom policy pin must be the exact policy document digest")
        manifest["custom_policy_sha256"]=pinned_custom_policy
    if proposal is not None:
        manifest["research_proposal"]={key:proposal[key] for key in (
            "request_id", "context_sha256", "diff_sha256", "source_sha256", "data_sha256")}
    if module_contract is not None:
        # The declared owner contract is part of the frozen bundle, and its digest
        # covers the source/helper/config/data/evaluation/result-schema/dependency pins.
        manifest["module_contract"]=module_contract
        manifest["module_contract_sha256"]=module_contract.get("contract_sha256")
    compatibility_config={key:value for key,value in config.items() if key!="steps"}
    compatibility={"source_sha256":manifest["source"]["sha256"],"source_files":source_records,
        "inputs":[item for item in input_files if item.get("kind")!="checkpoint"],"data_sha256":data_sha,
        "dependencies":dependency_records,"evaluation_sha256":manifest["evaluation_sha256"],
        "config":compatibility_config,"target_runtime":target_runtime}
    manifest["compatibility_sha256"]=sha256(json.dumps(compatibility,sort_keys=True,separators=(",",":"),allow_nan=False).encode())
    resume_bytes=None
    if spec.get("resume_state") is not None:
        resume_bytes=json.dumps(spec["resume_state"],sort_keys=True,separators=(",",":"),allow_nan=False).encode()
        record={"path":"input/resume-state.json","sha256":sha256(resume_bytes),"parent_run_id":spec.get("parent_run_id")}
        manifest["resume_checkpoint"]=record
        manifest["inputs"]["files"].append({"path":record["path"],"sha256":record["sha256"],"size_bytes":len(resume_bytes),"kind":"checkpoint"})
        input_payloads[record["path"]]=resume_bytes
    manifest["parent_run_id"]=spec.get("parent_run_id")
    manifest["protected_harness_sha256"]=sha256(protected_harness().encode())
    manifest_bytes=json.dumps(manifest,sort_keys=True,indent=2,allow_nan=False).encode(); manifest_hash=sha256(manifest_bytes)
    dest=(root/run_id).resolve(); root=root.resolve()
    if dest.parent!=root: raise ValueError("Bundle path escapes artifact root")
    dest.mkdir(parents=True,exist_ok=False); (dest/"input").mkdir(); (dest/"output").mkdir()
    (dest/"manifest.json").write_bytes(manifest_bytes); (dest/"manifest.sha256").write_text(manifest_hash,encoding="ascii")
    (dest/"workload.py").write_bytes(source); (dest/"workload.sha256").write_text(sha256(source),encoding="ascii")
    for relative,content in source_payloads.items():
        path=dest/relative;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(content)
    (dest/"config.json").write_bytes(config_bytes); (dest/"dependencies.lock.json").write_text(json.dumps(manifest["dependencies"],sort_keys=True,indent=2),encoding="utf-8")
    for relative,content in harness_sources.items():
        target=dest/"harness"/relative;target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(content)
    for relative,content in dependency_payloads.items():
        path=dest/relative;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(content)
    for record in input_files:
        path=dest/record["path"]
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(input_payloads[record["path"]])
    if resume_bytes is not None:(dest/"input"/"resume-state.json").write_bytes(resume_bytes)
    notebook=render_notebook(run_id,config,manifest_hash)
    (dest/"notebook.ipynb").write_text(json.dumps(notebook,sort_keys=True,indent=2),encoding="utf-8")
    (dest/"run_bundle.py").write_bytes(protected_harness().encode("utf-8"))
    verify_notebook(notebook)
    return dest,manifest_hash


def load_verified(bundle:Path,expected_manifest_sha256:str):
    root=bundle.resolve(); manifest_path=(root/"manifest.json").resolve()
    if manifest_path.parent!=root: raise ValueError("Manifest path escapes bundle root")
    raw=manifest_path.read_bytes()
    if sha256(raw)!=expected_manifest_sha256: raise ValueError("Bundle manifest does not match the durable run-intent hash")
    manifest=json.loads(raw)
    if manifest.get("schema_version")!=1 or not isinstance(manifest.get("recipe"),str) or not _RECIPE.fullmatch(manifest["recipe"]): raise ValueError("Unsupported bundle or recipe")
    for relative,key in (("workload.py","source"),("config.json",None)):
        data=(root/relative).read_bytes()
        expected=manifest["source"]["sha256"] if key else manifest["config_sha256"]
        if sha256(data)!=expected: raise ValueError(f"Pinned {relative} hash mismatch")
    for item in manifest.get("source_files",[]):
        path=(root/item["path"]).resolve()
        if root not in path.parents or not path.is_file() or path.stat().st_size!=item["size_bytes"] or sha256(path.read_bytes())!=item["sha256"]:raise ValueError("Pinned workload module is missing or changed")
    config=json.loads((root/"config.json").read_bytes())
    if config!=manifest["config"]: raise ValueError("Bundle configuration changed")
    for item in manifest["inputs"]["files"]:
        path=(root/item["path"]).resolve()
        if root not in path.parents or not path.is_file() or sha256(path.read_bytes())!=item["sha256"]:
            message="Resume checkpoint failed its pinned hash/path check" if item.get("kind")=="checkpoint" else "Pinned input is missing, modified or outside bundle"
            raise ValueError(message)
    deps=json.loads((root/"dependencies.lock.json").read_text(encoding="utf-8"))
    if deps!=manifest["dependencies"]: raise ValueError("Dependency lock changed")
    for item in deps.get("packages",[]):
        wheel=(root/item["path"]).resolve()
        if root not in wheel.parents or not wheel.is_file() or wheel.stat().st_size!=item["size_bytes"] or sha256(wheel.read_bytes())!=item["sha256"]:raise ValueError("Pinned dependency wheel is missing or modified")
    for item in manifest.get("harness_files",[]):
        path=(root/item["path"]).resolve()
        if root not in path.parents or not path.is_file() or sha256(path.read_bytes())!=item["sha256"]:raise ValueError("Protected runner harness file changed")
    notebook=json.loads((root/"notebook.ipynb").read_text(encoding="utf-8")); verify_notebook(notebook)
    if notebook!=render_notebook(manifest["run_id"],manifest["config"],expected_manifest_sha256): raise ValueError("Protected notebook differs from deterministic pinned template")
    harness=(root/"run_bundle.py").read_bytes()
    if sha256(harness)!=manifest["protected_harness_sha256"] or harness.decode("utf-8")!=protected_harness(): raise ValueError("Protected script harness changed")
    return manifest
