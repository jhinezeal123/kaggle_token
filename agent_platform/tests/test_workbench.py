from __future__ import annotations
import hashlib, json, os, subprocess, sys, time
from pathlib import Path
import pytest

from agent_platform.execution.bundle import create_bundle, load_verified
from agent_platform.execution.runner import execute_bundle, install_bundle_dependencies, validate_result
from agent_platform.infrastructure.local_notebook_env import LocalNotebookEnv
from agent_platform.apps.bootstrap import Platform
from agent_platform.apps.settings import Settings
from agent_platform.apps.api.main import create_app
from fastapi.testclient import TestClient
from agent_platform.domain.entities import Run
from agent_platform.domain.enums import RunStatus
from agent_platform.execution.bundle import RECIPES
from agent_platform.ports.notebook_env import CancellationReceipt
from agent_platform.application.run_execution_service import RunExecutionService

PROJECT=Path(__file__).resolve().parents[2]

def _spec(run_id="run_"+"a"*32,recipe="training.linear_synthetic",**more):
    source=PROJECT/"agent_platform"/"workloads"/("training_linear.py" if recipe.startswith("training") else "etc_processing.py")
    return {"recipe":recipe,"source_path":str(source.relative_to(PROJECT)).replace("\\","/"),"source_sha256":hashlib.sha256(source.read_bytes()).hexdigest(),
        "workspace_id":"ws_fixture","experiment_id":"exp_fixture","notebook_type":"TRAINING" if recipe.startswith("training") else "ETC","task_subtype":"Training" if recipe.startswith("training") else "Processing",
        "config":{"seed":17,"steps":40},"evaluation":{"schema":"synthetic_mse","version":"1","metric":"mse","direction":"minimize","dataset":"synthetic","split":"held-out","scope":"one point","seed":17,"synthetic_data_policy":"synthetic only"},
        "preflight":True,**more}

def test_protected_bundle_and_real_local_runner(tmp_path):
    artifacts=tmp_path/"artifacts";bundle,digest=create_bundle(artifacts,"run_"+"a"*32,_spec(),project_root=PROJECT)
    assert load_verified(bundle,digest)["recipe"]=="training.linear_synthetic"
    result=execute_bundle(bundle,digest,execution_id="fixture-exec")
    assert result["terminal_outcome"]=="SUCCEEDED" and result["measurements"]["mse"]>=0
    assert validate_result(bundle/"output"/"result.json",digest)["run_id"]=="run_"+"a"*32
    env=LocalNotebookEnv(PROJECT,artifacts,timeout_seconds=20)
    # A second immutable attempt has a distinct ID; receipt and completion are independently checked.
    bundle2,digest2=create_bundle(artifacts,"run_"+"b"*32,_spec("run_"+"b"*32),project_root=PROJECT)
    handle=env.prepare(str(bundle2),"run_"+"b"*32,digest2);receipt=env.submit(handle)
    deadline=time.monotonic()+20
    while time.monotonic()<deadline and env.inspect(receipt.handle).state=="RUNNING":time.sleep(.05)
    assert env.inspect(receipt.handle).state=="SUCCEEDED"
    assert env.collect(receipt.handle).result["terminal_outcome"]=="SUCCEEDED"
    assert env.pull_logs(receipt.handle,0,20).entries


def test_result_collection_verifies_bundle_without_local_runtime_equality(tmp_path,monkeypatch):
    bundle,digest=create_bundle(tmp_path/"artifacts","run_"+"a"*32,_spec(),project_root=PROJECT)
    execute_bundle(bundle,digest)
    import agent_platform.execution.runner as runner
    monkeypatch.setattr(runner,"verify_dependencies",lambda *args: (_ for _ in ()).throw(AssertionError("collector checked coordinator Python")))
    result=validate_result(bundle/"output"/"result.json",digest)
    assert result["terminal_outcome"]=="SUCCEEDED" and result["run_id"]=="run_"+"a"*32

def test_legacy_local_result_without_runtime_fields_remains_collectable(tmp_path):
    from agent_platform.execution.bundle import render_notebook, sha256
    run_id="run_"+"9"*32
    bundle,digest=create_bundle(tmp_path/"artifacts",run_id,_spec(run_id),project_root=PROJECT)
    execute_bundle(bundle,digest)
    manifest=json.loads((bundle/"manifest.json").read_text(encoding="utf-8"))
    manifest.pop("target_runtime",None)
    manifest_bytes=json.dumps(manifest,sort_keys=True,indent=2,allow_nan=False).encode()
    (bundle/"manifest.json").write_bytes(manifest_bytes)
    (bundle/"manifest.sha256").write_text(sha256(manifest_bytes),encoding="ascii")
    legacy_digest=sha256(manifest_bytes)
    notebook_bytes=json.dumps(render_notebook(run_id,manifest["config"],legacy_digest)).encode("utf-8")
    (bundle/"notebook.ipynb").write_bytes(notebook_bytes)
    result_path=bundle/"output"/"result.json"
    result=json.loads(result_path.read_text(encoding="utf-8"))
    result.pop("environment",None)
    for item in result["artifacts"]:
        if item["kind"]=="manifest":
            item["sha256"]=legacy_digest
            item["size_bytes"]=len(manifest_bytes)
        elif item["kind"]=="notebook":
            item["sha256"]=sha256(notebook_bytes)
            item["size_bytes"]=len(notebook_bytes)
    result_path.write_text(json.dumps(result),encoding="utf-8")
    validated=validate_result(result_path,legacy_digest)
    assert validated["run_id"]==run_id and "environment" not in validated

def test_target_python_is_pinned_separately_and_checked_in_results(tmp_path):
    run_id="run_"+"f"*32;target=f"{sys.version_info.major}.{sys.version_info.minor}"
    spec=_spec(run_id,provider="kaggle",target_runtime={"provider":"kaggle","python":target})
    bundle,digest=create_bundle(tmp_path/"artifacts",run_id,spec,project_root=PROJECT)
    manifest=load_verified(bundle,digest)
    assert manifest["dependencies"]["python"]==f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    assert manifest["target_runtime"]=={"provider":"kaggle","python":target}
    execute_bundle(bundle,digest)
    assert validate_result(bundle/"output"/"result.json",digest)["environment"]["python"].startswith(target+".")
    result_path=bundle/"output"/"result.json";result=json.loads(result_path.read_text(encoding="utf-8"))
    result["environment"]["python"]="3.1.0";result_path.write_text(json.dumps(result),encoding="utf-8")
    with pytest.raises(ValueError,match="target runtime"):
        validate_result(result_path,digest)
    with pytest.raises(ValueError,match="pinned target_runtime"):
        create_bundle(tmp_path/"other", "run_"+"e"*32, _spec("run_"+"e"*32,provider="kaggle"), project_root=PROJECT)

def test_bundle_detects_rehashed_notebook_tampering_and_input_traversal(tmp_path):
    bundle,digest=create_bundle(tmp_path/"artifacts","run_"+"c"*32,_spec("run_"+"c"*32),project_root=PROJECT)
    notebook=json.loads((bundle/"notebook.ipynb").read_text())
    notebook["cells"][2]["source"]=["raise RuntimeError('tampered')\n"]
    notebook["cells"][2]["metadata"]["sha256"]=hashlib.sha256("raise RuntimeError('tampered')\n".encode()).hexdigest()
    (bundle/"notebook.ipynb").write_text(json.dumps(notebook))
    with pytest.raises(ValueError,match="template"):
        load_verified(bundle,digest)
    unsafe=_spec("run_"+"d"*32,source_path="agent_platform/workloads/../../apps/api/main.py")
    with pytest.raises(ValueError,match="outside"):
        create_bundle(tmp_path/"artifacts","run_"+"d"*32,unsafe,project_root=PROJECT)

def test_training_resume_state_is_copied_and_hash_pinned(tmp_path):
    state={"checkpoint_schema":1,"step":7,"model":{"weight":1.25}}
    spec=_spec("run_"+"8"*32,resume_state=state,parent_run_id="run_"+"7"*32)
    bundle,digest=create_bundle(tmp_path/"artifacts","run_"+"8"*32,spec,project_root=PROJECT)
    manifest=load_verified(bundle,digest)
    copied=bundle/"input"/"resume-state.json"
    assert json.loads(copied.read_text())==state
    assert hashlib.sha256(copied.read_bytes()).hexdigest()==manifest["resume_checkpoint"]["sha256"]

def test_comparability_identity_excludes_baseline_and_code_variants(tmp_path):
    first=_spec("run_"+"1"*32,baseline={"name":"baseline A"},data_spec={"dataset":"sample","split":"holdout"})
    first_bundle,first_digest=create_bundle(tmp_path/"artifacts", "run_"+"1"*32,first,project_root=PROJECT)
    second={**first,"baseline":{"name":"baseline B"},"config":{"seed":42,"steps":80}}
    second_bundle,second_digest=create_bundle(tmp_path/"artifacts", "run_"+"2"*32,second,project_root=PROJECT)
    one,two=load_verified(first_bundle,first_digest),load_verified(second_bundle,second_digest)
    assert one["data_sha256"]==two["data_sha256"]
    assert one["baseline_sha256"]!=two["baseline_sha256"]
    changed={**first,"data_spec":{"dataset":"sample","split":"training"}}
    changed_bundle,changed_digest=create_bundle(tmp_path/"artifacts", "run_"+"3"*32,changed,project_root=PROJECT)
    assert load_verified(changed_bundle,changed_digest)["data_sha256"]!=one["data_sha256"]

def test_comparison_verdict_keeps_code_and_config_variants_comparable():
    from agent_platform.application.comparison import compare_runs
    evaluation={"schema":"mse","version":"1","metric":"mse","direction":"minimize","dataset":"sample","split":"holdout","scope":"fixed","seed":0,"synthetic_data_policy":"synthetic"}
    left=Run(workspace_id="ws",experiment_id="exp",provider="local",requested_by="owner",spec_snapshot={"execution_spec":{"notebook_type":"TRAINING","task_subtype":"Training","data_path_sha256":"same","data_spec":{"split":"holdout"},"evaluation":evaluation,"source_sha256":"a","source_hashes":{"helper.py":"1"},"config":{"steps":10}}})
    right=Run(workspace_id="ws",experiment_id="exp",provider="local",requested_by="owner",spec_snapshot={"execution_spec":{"notebook_type":"TRAINING","task_subtype":"Training","data_path_sha256":"same","data_spec":{"split":"holdout"},"evaluation":evaluation,"source_sha256":"b","source_hashes":{"helper.py":"2"},"config":{"steps":20}}})
    left.transition(RunStatus.QUEUED);left.transition(RunStatus.STARTING);left.transition(RunStatus.RUNNING);left.transition(RunStatus.SUCCEEDED);left.record_metric("mse",2,primary=True)
    right.transition(RunStatus.QUEUED);right.transition(RunStatus.STARTING);right.transition(RunStatus.RUNNING);right.transition(RunStatus.SUCCEEDED);right.record_metric("mse",1,primary=True)
    verdict=compare_runs(left,right)
    assert verdict["comparable"] and verdict["source_changed"] and verdict["config_changed"] and verdict["helpers_changed"]

def test_copied_bundle_runner_needs_no_coordinator_import(tmp_path):
    run_id="run_"+"6"*32;bundle,digest=create_bundle(tmp_path/"artifacts",run_id,_spec(run_id),project_root=PROJECT)
    env={key:os.environ[key] for key in ("PATH","SystemRoot","WINDIR","TEMP","TMP","SystemDrive") if key in os.environ}
    env["AILAB_EXPECTED_MANIFEST_SHA256"]=digest
    child=subprocess.run([sys.executable,"-I",str(bundle/"run_bundle.py")],cwd=tmp_path,env=env,capture_output=True,text=True,timeout=20)
    assert child.returncode==0,child.stderr[-1000:]
    assert validate_result(bundle/"output"/"result.json",digest)["run_id"]==run_id
    notebook_id="run_"+"4"*32;notebook_bundle,notebook_digest=create_bundle(tmp_path/"artifacts",notebook_id,_spec(notebook_id),project_root=PROJECT)
    notebook=json.loads((notebook_bundle/"notebook.ipynb").read_text(encoding="utf-8"))
    code="\n".join("exec("+repr("".join(cell["source"]))+", globals())" for cell in notebook["cells"])
    notebook_env={**env,"AILAB_BUNDLE_PATH":str(notebook_bundle)}
    executed=subprocess.run([sys.executable,"-I","-c",code],cwd=tmp_path,env=notebook_env,capture_output=True,text=True,timeout=30)
    assert executed.returncode==0,executed.stderr[-1000:]
    assert validate_result(notebook_bundle/"output"/"result.json",notebook_digest)["run_id"]==notebook_id


def test_kaggle_collection_stages_only_verified_nested_outputs_and_retries_atomically(tmp_path,monkeypatch):
    from datetime import datetime,timezone
    import shutil
    from agent_platform.infrastructure.kaggle_notebook_env import KaggleNotebookEnv
    from agent_platform.ports.notebook_env import RunObservation
    run_id="run_"+"d"*32
    bundle,digest=create_bundle(tmp_path/"artifacts",run_id,_spec(run_id),project_root=PROJECT)
    deployment=tmp_path/"deployment";shutil.copytree(bundle,deployment)
    execute_bundle(deployment,digest)
    nested=deployment/"output"/"reports"/"model"/"summary.json"
    nested.parent.mkdir(parents=True,exist_ok=True);nested.write_text('{"verified":true}',encoding="utf-8")
    (deployment/"output"/"completion.json").write_text(json.dumps({"run_id":run_id,"terminal_outcome":"SUCCEEDED"}),encoding="utf-8")
    (deployment/"output"/"runner.log").write_text("fixture completed\n",encoding="utf-8")
    (deployment/"output"/"telemetry.jsonl").write_text('{"step":1}\n',encoding="utf-8")
    result_path=deployment/"output"/"result.json"
    result=json.loads(result_path.read_text(encoding="utf-8"))
    result["artifacts"].append({"kind":"model","path":"output/reports/model/summary.json",
        "sha256":hashlib.sha256(nested.read_bytes()).hexdigest(),"size_bytes":nested.stat().st_size})
    result_path.write_text(json.dumps(result,sort_keys=True),encoding="utf-8")
    contents={}
    file_records=[]
    for source in deployment.rglob("*"):
        if not source.is_file() or "output" in source.relative_to(deployment).parts:continue
        rel=source.relative_to(deployment).as_posix();file_records.append({"file_name":"ailab_bundle/"+rel,"url":"fixture://"+rel})
    for source in (deployment/"output").rglob("*"):
        if source.is_file():
            rel=source.relative_to(deployment).as_posix();contents["fixture://"+rel]=source.read_bytes()
            file_records.append({"file_name":"ailab_bundle/"+rel,"url":"fixture://"+rel})
    class Client:
        fail_nested=True
        def identity(self):return {"active":True,"username":"alice"}
        def output_page(self,username,slug,version,token):
            assert token is None
            return {"files":file_records,"next_page_token":""}
        def download_output(self,url,*,max_bytes=8_000_000):
            if url.endswith("reports/model/summary.json") and self.fail_nested:
                self.fail_nested=False
                raise TimeoutError("interrupted fixture download")
            return contents[url]
        def close(self):pass
    cookie_file=tmp_path/"fixture-cookie.json";cookie_file.write_text('{"cookies":[]}',encoding="utf-8")
    client=Client();env=KaggleNotebookEnv(tmp_path/"packages",lambda ref:None,lambda ref:{"api_token":"fixture","cookie_file":str(cookie_file)},client_factory=lambda *args:client)
    import agent_platform.infrastructure.kaggle_notebook_env as adapter
    from pathlib import PurePosixPath
    snapshot={"status":"SUCCEEDED","kernel_session_id":125,"script_version_id":124,"files":[
        {"full_path":record["file_name"],"name":PurePosixPath(record["file_name"]).name,
         "url":record["url"],"size":len(contents[record["url"]])} for record in file_records if record["url"] in contents]}
    monkeypatch.setattr(adapter,"_bounded_remote_call",lambda *args,**kwargs:snapshot)
    env._handle=lambda handle:{"run_id":run_id,"version":1,"bundle_ref":str(bundle),"manifest_sha256":digest,
        "username":"alice","slug":"alice/ailab-"+run_id[4:],"account_ref":"alice.txt",
        "kernel_id":123,"script_version_id":124,"session_id":125}
    env.inspect=lambda handle:RunObservation("SUCCEEDED",datetime.now(timezone.utc))
    with pytest.raises(TimeoutError,match="interrupted fixture"):
        env.collect("opaque")
    assert all(not item.is_file() for item in (bundle/"output").rglob("*"))
    collected=env.collect("opaque")
    assert collected.result["run_id"]==run_id
    assert (bundle/"output"/"reports"/"model"/"summary.json").is_file()
    assert not (bundle/"output"/"summary.json").exists()
    assert env.collect("opaque").result["run_id"]==run_id
    (bundle/"output"/"reports"/"model"/"summary.json").write_text("tampered",encoding="utf-8")
    with pytest.raises(RuntimeError,match="conflicts"):
        env.collect("opaque")
    assert (bundle/"output"/"reports"/"model"/"summary.json").read_text(encoding="utf-8")=="tampered"

def test_pinned_offline_wheel_installs_in_isolated_environment(tmp_path):
    import base64,csv,hashlib,io,zipfile
    wheel_dir=PROJECT/"agent_platform"/"wheelhouse";wheel_dir.mkdir(exist_ok=True)
    wheel=wheel_dir/"tiny_wheel_probe-1.0.0-py3-none-any.whl"
    entries={"tiny_wheel_probe.py":b"VALUE = 'offline-ok'\n",
        "tiny_wheel_probe-1.0.0.dist-info/METADATA":b"Metadata-Version: 2.1\nName: tiny-wheel-probe\nVersion: 1.0.0\n\n",
        "tiny_wheel_probe-1.0.0.dist-info/WHEEL":b"Wheel-Version: 1.0\nGenerator: ailab-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"}
    rows=[]
    for name,content in entries.items():
        digest=base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode()
        rows.append((name,"sha256="+digest,str(len(content))))
    rows.append(("tiny_wheel_probe-1.0.0.dist-info/RECORD","",""))
    record=io.StringIO();csv.writer(record,lineterminator="\n").writerows(rows)
    entries["tiny_wheel_probe-1.0.0.dist-info/RECORD"]=record.getvalue().encode()
    try:
        with zipfile.ZipFile(wheel,"w") as archive:
            for name,content in entries.items():archive.writestr(name,content)
        raw=wheel.read_bytes();spec=_spec("run_"+"5"*32,dependencies=[{"name":"tiny-wheel-probe","version":"1.0.0","wheel_path":wheel.relative_to(PROJECT).as_posix(),"sha256":hashlib.sha256(raw).hexdigest()}])
        bundle,digest=create_bundle(tmp_path/"artifacts",spec.get("run_id","run_"+"5"*32),spec,project_root=PROJECT)
        python=install_bundle_dependencies(bundle,digest,tmp_path/"venvs")
        probe=subprocess.run([python,"-c","import tiny_wheel_probe; print(tiny_wheel_probe.VALUE)"],capture_output=True,text=True,timeout=15)
        assert probe.returncode==0 and probe.stdout.strip()=="offline-ok",probe.stderr
        env=LocalNotebookEnv(PROJECT,tmp_path/"artifacts",timeout_seconds=30)
        receipt=env.submit(env.prepare(str(bundle),"run_"+"5"*32,digest));deadline=time.monotonic()+30
        while time.monotonic()<deadline:
            observed=env.inspect(receipt.handle)
            if observed.state!="RUNNING":break
            time.sleep(.05)
        assert observed.state=="SUCCEEDED",observed
        assert validate_result(bundle/"output"/"result.json",digest)["run_id"]=="run_"+"5"*32
        (bundle/"wheelhouse"/wheel.name).write_bytes(b"modified")
        with pytest.raises(ValueError,match="dependency wheel"):
            load_verified(bundle,digest)
    finally:wheel.unlink(missing_ok=True)

def test_result_identity_and_artifact_traversal_rejected(tmp_path):
    bundle,digest=create_bundle(tmp_path/"artifacts","run_"+"e"*32,_spec("run_"+"e"*32),project_root=PROJECT)
    result=execute_bundle(bundle,digest)
    result["run_id"]="run_other"
    (bundle/"output"/"result.json").write_text(json.dumps(result))
    with pytest.raises(ValueError,match="different run"):
        validate_result(bundle/"output"/"result.json",digest)

def test_local_log_cursor_keeps_repeats_and_utf8_boundaries(tmp_path):
    run_id="run_"+"9"*32;bundle,digest=create_bundle(tmp_path/"artifacts",run_id,_spec(run_id),project_root=PROJECT)
    env=LocalNotebookEnv(PROJECT,tmp_path/"artifacts")
    handle=json.dumps({"adapter":"local-v1","execution_id":"test-generation","run_id":run_id,"bundle_ref":str(bundle.resolve()),"manifest_sha256":digest,"deadline_epoch":time.time()+60})
    path=bundle/"output"/"runner.log";path.write_bytes(b"same\nsame\ncaf\xc3")
    first=env.pull_logs(handle,"0",2)
    assert [item["text"] for item in first.entries]==["same","same"] and first.has_more
    assert first.generation=="test-generation"
    second=env.pull_logs(handle,first.next_cursor,10)
    assert not second.entries and second.next_cursor==first.next_cursor
    with path.open("ab") as stream:stream.write(b"\xa9\npartial")
    third=env.pull_logs(handle,first.next_cursor,10)
    assert [item["text"] for item in third.entries]==["café"]
    final=env.pull_logs(handle,third.next_cursor,10,final=True)
    assert [item["text"] for item in final.entries]==["partial"] and final.next_cursor==str(path.stat().st_size)

def test_workspace_log_delta_and_cursor_commit_atomically(platform):
    platform.scheduler.stop()
    ws=platform.workspaces.create(name="Log cursor",slug="log-cursor",actor_id=platform.settings.local_user)
    runtime=platform.workspace(ws.id)
    exp=runtime.experiments.create(workspace_id=ws.id,name="Log cursor run",objective="persist exact source cursor",actor_id=platform.settings.local_user)
    runtime.experiments.attach_code(exp.id,code_ref="local:training.linear_synthetic",notebook_path=None,actor_id=platform.settings.local_user)
    run=runtime.runs.launch(exp.id,provider="local",actor_id=platform.settings.local_user)
    before=runtime.workbench.log_cursor(run.id)
    entries=[{"text":"repeat"},{"text":"repeat"}]
    assert runtime.workbench.ingest_log_delta(run.id,before,"source-A","opaque-cursor-2",entries)
    after=runtime.workbench.log_cursor(run.id)
    assert after.generation=="source-A" and after.cursor=="opaque-cursor-2"
    assert not runtime.workbench.ingest_log_delta(run.id,before,"source-A","opaque-cursor-2",entries)
    reopened=type(runtime.workbench)(runtime.session).log_cursor(run.id)
    assert reopened==after
    page=runtime.workbench.logs(run.id)
    assert [item["text"] for item in page["items"]]==["repeat","repeat"]
    long_text="café"*1500;cursor=runtime.workbench.log_cursor(run.id)
    assert runtime.workbench.ingest_log_delta(run.id,cursor,"source-A","opaque-cursor-3",[{"text":long_text}])
    page=runtime.workbench.logs(run.id,2,10)
    assert "".join(item["text"] for item in page["items"])==long_text

def test_sqlite_log_retention_reports_pruned_cursor_gap(platform):
    platform.scheduler.stop();ws=platform.workspaces.create(name="Log retention",slug="log-retention",actor_id=platform.settings.local_user);runtime=platform.workspace(ws.id)
    exp=runtime.experiments.create(workspace_id=ws.id,name="Retention",objective="retain bounded logs",actor_id=platform.settings.local_user)
    runtime.experiments.attach_code(exp.id,code_ref="local:retention-fixture",notebook_path=None,actor_id=platform.settings.local_user)
    run=runtime.runs.launch(exp.id,provider="local",actor_id=platform.settings.local_user,request_key="retention")
    cursor=runtime.workbench.log_cursor(run.id)
    for batch in range(11):
        entries=[{"text":f"row-{batch*1000+i}"} for i in range(1000)]
        next_cursor=str(batch+1)
        assert runtime.workbench.ingest_log_delta(run.id,cursor,"retention-test",next_cursor,entries)
        from agent_platform.ports.workbench import LogCursor
        cursor=LogCursor("retention-test",next_cursor)
    page=runtime.workbench.logs(run.id,0,10)
    assert page["gap"] and page["retained_from"]>1 and page["retained_to"]==11000

def test_monitor_drains_large_log_backlog_and_split_utf8_before_success(platform):
    platform.scheduler.stop()
    source=PROJECT/"agent_platform"/"workloads"/"_test_log_ingest.py"
    source.write_text("import os,time,json\nfrom pathlib import Path\ndef preflight(context): return {'passed': True, 'scope': 'log cursor test'}\ndef run(context):\n for _ in range(650): os.write(1,b'repeated-row\\n')\n os.write(1,b'split-line-\\xe2')\n time.sleep(0.25)\n os.write(1,b'\\x82\\xac\\n')\n out=Path(context['output_dir']);out.mkdir(parents=True,exist_ok=True);(out/'report.txt').write_text('completed');(out/'task-output.json').write_text(json.dumps({'description':'log drain acceptance'}))\n return {'measurements':{},'payload':{'description':'log drain acceptance'},'artifacts':[{'kind':'task-output','path':'task-output.json'},{'kind':'report','path':'report.txt'}]}\n",encoding="utf-8")
    try:
        ws=platform.workspaces.create(name="Log drain",slug="log-drain",actor_id=platform.settings.local_user)
        runtime=platform.workspace(ws.id)
        exp=runtime.experiments.create(workspace_id=ws.id,name="Large log",objective="drain bounded source cursor",actor_id=platform.settings.local_user)
        runtime.experiments.attach_code(exp.id,code_ref="local:custom-log",notebook_path=None,actor_id=platform.settings.local_user)
        run_id="run_"+"a"*32;spec=_spec(run_id,recipe="etc.processing_csv",task_subtype="Other",source_path=source.relative_to(PROJECT).as_posix(),source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),workspace_id=ws.id,experiment_id=exp.id,preflight=False)
        run=Run(workspace_id=ws.id,experiment_id=exp.id,provider="local",requested_by=platform.settings.local_user,spec_snapshot={"execution_spec":spec})
        run.transition(RunStatus.QUEUED);run.error_message="Previous submission was ambiguous";runtime.run_repository.save(run)
        job=runtime.jobs.enqueue("run.submit",{"run_id":run.id,"execution_spec":spec})
        claimed=runtime.jobs.dequeue(kind="run.submit",require_execution=True);assert claimed and claimed.id==job.id
        bundle,digest=create_bundle(platform.catalog.data_dir/"artifacts",run.id,spec,project_root=PROJECT)
        handle=platform.notebook_env.prepare(str(bundle),run.id,digest);receipt=platform.notebook_env.submit(handle)
        run.transition(RunStatus.STARTING);runtime.run_repository.save(run)
        run.transition(RunStatus.RUNNING);runtime.run_repository.save(run)
        runtime.workbench.save_execution(run.id,"RUNNING",handle,manifest_sha256=digest,bundle_ref=str(bundle))
        runtime.execution.monitor(run.id,receipt.handle,claimed,digest,str(bundle))
        final=runtime.runs.require(run.id)
        assert final.status==RunStatus.SUCCEEDED
        assert final.error_message is None
        lines=runtime.workbench.logs(run.id,limit=10000)["items"]
        texts=[item["text"] for item in lines]
        assert texts.count("repeated-row")==650
        assert texts.count("split-line-€")==1
        assert runtime.workbench.log_cursor(run.id).generation==json.loads(receipt.handle)["execution_id"]
    finally:source.unlink(missing_ok=True)

def test_api_real_local_training_and_truthful_waiting_request(platform):
    with TestClient(create_app(platform=platform),base_url="http://127.0.0.1",client=("127.0.0.1",50001)) as client:
        response=client.post("/v1/workspaces",json={"name":"Local","slug":"local"});assert response.status_code==201,response.text
        ws=response.json();base=f"/v1/workspaces/{ws['id']}"
        cfg=client.put(base+"/config",json={"baseline":{"name":"synthetic baseline"},"data":{"name":"synthetic"},"evaluation":{}})
        assert cfg.status_code==200 and cfg.json()["baseline"]["name"]=="synthetic baseline"
        ask=client.post(base+"/requests",json={"text":"compare baseline","task_kind":"TRAINING"})
        assert ask.status_code==202 and ask.json()["status"]=="WAITING_USER"
        assert "configure and authorize a local agent CLI profile" in ask.json()["required_action"]
        assert ask.json()["stages"][-1]["state"]=="WAITING_USER"
        assert client.get(base+"/requests/"+ask.json()["id"]).json()["stages"]==ask.json()["stages"]
        exp=client.post(base+"/experiments",json={"name":"CPU sample","objective":"exercise local harness","code_ref":"built-in","config":{"recipe":"training.linear_synthetic","run_config":{"step_delay_seconds":0.015}}}).json()
        unsupported=client.post(base+f"/experiments/{exp['id']}/runs",json={"provider":"unconfigured-provider","steps":100})
        assert unsupported.status_code==422 and "local CPU jobs only" in unsupported.json()["detail"]
        created=client.post(base+f"/experiments/{exp['id']}/runs",json={"provider":"local","steps":100})
        assert created.status_code==202,created.text
        run_id=created.json()["id"];deadline=time.monotonic()+20;observations=[]
        while time.monotonic()<deadline:
            run=client.get(base+f"/runs/{run_id}").json()
            if run["status"]=="RUNNING" and run["progress"] is not None:observations.append(run)
            if run["status"] in {"SUCCEEDED","FAILED","SUBMISSION_UNCERTAIN"}:break
            time.sleep(.1)
        assert run["status"]=="SUCCEEDED",run
        assert run["metrics"]["mse"]>=0
        assert any(0<item["progress"]<1 and "mse" in item["metrics"] and item["eta_seconds"] is not None for item in observations),observations
        history=client.get(base+f"/events?aggregate_id={run_id}&limit=200").json()
        assert any(event["event_type"]=="run.observed" and "mse" in event["payload"]["metrics"] for event in history)
        artifacts=client.get(base+f"/runs/{run_id}/artifacts").json()
        assert {a["kind"] for a in artifacts} >= {"bundle","notebook","source","config","report","checkpoint"}
        page_one=client.get(base+f"/runs/{run_id}/artifacts?after=0&limit=2").json()
        page_two=client.get(base+f"/runs/{run_id}/artifacts?after=2&limit=2").json()
        assert len(page_one)==2 and len(page_two)==2 and not ({a["id"] for a in page_one}&{a["id"] for a in page_two})
        assert client.get(base+f"/runs/{run_id}/artifacts?limit=501").status_code==422
        source_artifact=next(a for a in artifacts if a["kind"]=="source" and a["relative_path"]=="workload.py")
        content=client.get(base+f"/runs/{run_id}/artifacts/{source_artifact['id']}/content")
        assert content.status_code==200 and b"def run" in content.content
        variant=client.post(base+f"/experiments/{exp['id']}/runs",json={"provider":"local","steps":20},headers={"Idempotency-Key":"comparison-variant"})
        assert variant.status_code==202,variant.text
        variant_id=variant.json()["id"];deadline=time.monotonic()+20
        while time.monotonic()<deadline:
            status=client.get(base+f"/runs/{variant_id}").json()["status"]
            if status in {"SUCCEEDED","FAILED","SUBMISSION_UNCERTAIN"}:break
            time.sleep(.05)
        assert status=="SUCCEEDED",status
        comparison=client.get(base+f"/runs/{run_id}/compare/{variant_id}")
        assert comparison.status_code==200 and comparison.json()["comparable"] and comparison.json()["config_changed"]
        assert client.get(base+f"/runs/{run_id}/logs").json()["items"]
        assert client.post(base+f"/runs/{run_id}/notes",json={"body":"private durable note"}).status_code==204
        assert "private durable note" in client.get(base+f"/runs/{run_id}").json()["notes"]
        assert client.post(base+f"/runs/{run_id}/comments",json={"body":"workspace discussion"}).status_code==201
        for body in ("second discussion", "third discussion"):
            assert client.post(base+f"/runs/{run_id}/comments",json={"body":body}).status_code==201
        all_comments=client.get(base+f"/runs/{run_id}/comments?limit=10").json()
        first_comment=client.get(base+f"/runs/{run_id}/comments?after=0&limit=1").json()
        second_comment=client.get(base+f"/runs/{run_id}/comments?after=1&limit=1").json()
        assert len(all_comments)==3 and first_comment==all_comments[:1] and second_comment==all_comments[1:2]
        assert client.get(base+f"/runs/{run_id}/comments?limit=501").status_code==422
        stored=platform.workspace(ws["id"]).workbench.list_requests()
        assert stored[0]["id"]==ask.json()["id"] and stored[0]["stages"][-1]["state"]=="WAITING_USER"


def test_api_gated_kaggle_runtime_probe_persists_exact_intent_without_dispatch(platform,monkeypatch):
    from fastapi.testclient import TestClient
    from agent_platform.apps.api.main import create_app

    # Keep the real temporary catalog/workspace repositories but stop dispatch:
    # this verifies the public intent path without making an upstream request.
    platform.scheduler.stop()
    account={"account_ref":"fixture.txt","provider":"kaggle","username":"fixture-owner","identity_verified":True}
    monkeypatch.setattr(platform.catalog,"account_snapshots",lambda:[account])
    state={"ready":False,"enabled":False,"account_ref":"fixture.txt","target_python":"discover",
           "reason":"Policy is disabled","max_runtime_seconds":60}
    monkeypatch.setattr(platform.kaggle_gate,"status",lambda account_ref=None:dict(state))
    with TestClient(create_app(platform=platform),base_url="http://127.0.0.1",client=("127.0.0.1",50117)) as client:
        workspace=client.post("/v1/workspaces",json={"name":"Probe","slug":"probe"}).json()
        base=f"/v1/workspaces/{workspace['id']}"
        evaluation={"schema":"synthetic_mse","version":"1","metric":"mse","direction":"minimize",
            "dataset":"synthetic","split":"held-out","scope":"one point","seed":17,
            "synthetic_data_policy":"synthetic only"}
        assert client.put(base+"/config",json={"baseline":{},"data":{},"evaluation":evaluation}).status_code==200
        experiment=client.post(base+"/experiments",json={"name":"Bounded probe","objective":"discover runtime",
            "code_ref":"built-in","config":{"recipe":"training.linear_synthetic","run_config":{"steps":20,"seed":17},"preflight":True}}).json()
        endpoint=base+f"/experiments/{experiment['id']}/runs"
        for body in ({"provider":"kaggle","account_ref":"fixture.txt"},
                     {"provider":"kaggle"},
                     {"provider":"kaggle","account_ref":"other.txt"},
                     {"provider":"kaggle","account_ref":"fixture.txt","accelerator":"GPU"}):
            rejected=client.post(endpoint,json=body)
            assert rejected.status_code==422,rejected.text
        runtime=platform.workspace(workspace["id"])
        assert runtime.runs.list(workspace_id=workspace["id"])==[]
        state.update(ready=True,enabled=True,reason="test-only reviewed policy")
        accepted=client.post(endpoint,json={"provider":"kaggle","account_ref":"fixture.txt","accelerator":"CPU"},
            headers={"Idempotency-Key":"g1-runtime-probe-intent"})
        assert accepted.status_code==202,accepted.text
        run=accepted.json();assert run["provider"]=="kaggle" and run["account_ref"]=="fixture.txt" and run["status"]=="QUEUED"
        saved=platform.workspace(workspace["id"]).runs.require(run["id"])
        execution=saved.spec_snapshot["execution_spec"]
        assert execution["target_runtime"]=={"provider":"kaggle","python":"discover","mode":"runtime_probe"}
        assert execution["account_username"]=="fixture-owner" and execution["config"]=={"steps":20,"seed":17}
        assert execution["timeout_seconds"]==60 and execution["max_output_bytes"]==1_000_000
        import sqlite3
        with sqlite3.connect(platform.catalog.workspace_path(workspace["id"])) as db:
            jobs=db.execute("SELECT kind,payload FROM jobs").fetchall()
        assert len(jobs)==1 and jobs[0][0]=="run.submit"
        assert json.loads(jobs[0][1])["execution_spec"]==execution
        assert client.get(base+f"/runs/{run['id']}").json()["status"]=="QUEUED"


def test_artifact_after_first_page_remains_downloadable_by_scoped_id(platform,tmp_path):
    import hashlib
    from fastapi.testclient import TestClient
    from agent_platform.apps.api.main import create_app
    ws=platform.workspaces.create(name="Paged evidence",slug="paged-evidence",actor_id=platform.settings.local_user)
    runtime=platform.workspace(ws.id)
    experiment=runtime.experiments.create(workspace_id=ws.id,name="Fixture",objective="page artifact metadata",
        actor_id=platform.settings.local_user)
    runtime.experiments.attach_code(experiment.id,code_ref="fixture",notebook_path=None,actor_id=platform.settings.local_user)
    run=runtime.runs.launch(experiment.id,provider="local",account_ref=None,actor_id=platform.settings.local_user,
        request_key="paged-artifact-fixture",execution_spec=None)
    bundle=tmp_path/"bundle";bundle.mkdir()
    runtime.workbench.save_execution(run.id,"SUCCEEDED","fixture-handle",manifest_sha256="a"*64,bundle_ref=str(bundle))
    for index in range(101):
        relative=f"output/item-{index:03}.txt";content=f"artifact-{index}".encode()
        target=bundle/relative;target.parent.mkdir(exist_ok=True);target.write_bytes(content)
        runtime.workbench.add_artifact(run.id,"output",relative,hashlib.sha256(content).hexdigest(),len(content))
    pages=[]
    with TestClient(create_app(platform=platform),base_url="http://127.0.0.1",client=("127.0.0.1",50081)) as client:
        pages.append(client.get(f"/v1/workspaces/{ws.id}/runs/{run.id}/artifacts?limit=100").json())
        pages.append(client.get(f"/v1/workspaces/{ws.id}/runs/{run.id}/artifacts?after=100&limit=100").json())
        assert len(pages[0])==100 and len(pages[1])==1
        last=pages[1][0]
        response=client.get(f"/v1/workspaces/{ws.id}/runs/{run.id}/artifacts/{last['id']}/content")
        assert response.status_code==200 and response.content==b"artifact-100"
        assert client.get(f"/v1/workspaces/{ws.id}/runs/{run.id}/artifacts?after={2**100}").status_code==422

def test_cancelled_run_checkpoint_resumes_as_linked_api_attempt(platform):
    with TestClient(create_app(platform=platform),base_url="http://127.0.0.1",client=("127.0.0.1",50002)) as client:
        ws=client.post("/v1/workspaces",json={"name":"Resume","slug":"resume"}).json();base=f"/v1/workspaces/{ws['id']}"
        exp=client.post(base+"/experiments",json={"name":"Resume CPU","objective":"resume a real checkpoint","code_ref":"built-in","config":{"recipe":"training.linear_synthetic","run_config":{"step_delay_seconds":0.03}}}).json()
        created=client.post(base+f"/experiments/{exp['id']}/runs",headers={"Idempotency-Key":"resume-source"},json={"provider":"local","steps":200,"preflight":False})
        assert created.status_code==202,created.text
        source_id=created.json()["id"];runtime=platform.workspace(ws["id"]);deadline=time.monotonic()+15;saved=None
        while time.monotonic()<deadline:
            saved=runtime.workbench.execution(source_id)
            if saved and Path(saved.bundle_ref,"output","checkpoint.json").is_file():break
            time.sleep(.05)
        assert saved and Path(saved.bundle_ref,"output","checkpoint.json").is_file()
        cancelled=client.post(base+f"/runs/{source_id}/cancel")
        assert cancelled.status_code==202,cancelled.text
        deadline=time.monotonic()+15
        while time.monotonic()<deadline:
            source=client.get(base+f"/runs/{source_id}").json()
            if source["status"] in {"CANCELLED","FAILED","SUBMISSION_UNCERTAIN"}:break
            time.sleep(.05)
        assert source["status"]=="CANCELLED",source
        checkpoint=client.get(base+f"/runs/{source_id}/artifacts").json()
        assert any(item["kind"]=="checkpoint" for item in checkpoint),checkpoint
        workload=PROJECT/"agent_platform"/"workloads"/"training_linear.py";original_source=workload.read_bytes()
        workload.write_bytes(original_source+b"\n# changed after the source attempt stopped\n")
        try:
            resumed=client.post(base+f"/runs/{source_id}/resume",headers={"Idempotency-Key":"resume-child"},json={"additional_steps":10})
            assert resumed.status_code==202,resumed.text
            child_id=resumed.json()["id"];deadline=time.monotonic()+10;child_saved=None
            while time.monotonic()<deadline:
                child_saved=runtime.workbench.execution(child_id)
                if child_saved:break
                time.sleep(.05)
            assert child_saved
            child_manifest=load_verified(Path(child_saved.bundle_ref),child_saved.manifest_sha256)
            assert child_manifest["source"]["sha256"]==hashlib.sha256(original_source).hexdigest()
        finally:workload.write_bytes(original_source)
        deadline=time.monotonic()+20
        while time.monotonic()<deadline:
            child=client.get(base+f"/runs/{child_id}").json()
            if child["status"] in {"SUCCEEDED","FAILED","SUBMISSION_UNCERTAIN"}:break
            time.sleep(.1)
        assert child["status"]=="SUCCEEDED",child
        assert child["spec_snapshot"]["execution_spec"]["parent_run_id"]==source_id
        result_artifact=next(item for item in client.get(base+f"/runs/{child_id}/artifacts").json() if item["kind"]=="report")
        content=client.get(base+f"/runs/{child_id}/artifacts/{result_artifact['id']}/content")
        assert content.status_code==200 and f"Run: `{child_id}`".encode() in content.content

def test_local_process_failure_receipt_is_known_failure_not_unknown(tmp_path):
    source=PROJECT/"agent_platform"/"workloads"/"_test_preflight_failure.py"
    source.write_text("def preflight(context):\n    raise ValueError('expected preflight rejection')\ndef run(context):\n    raise AssertionError('main must be blocked')\n",encoding="utf-8")
    try:
        spec=_spec("run_"+"f"*32,source_path=source.relative_to(PROJECT).as_posix(),source_sha256=hashlib.sha256(source.read_bytes()).hexdigest())
        bundle,digest=create_bundle(tmp_path/"artifacts",spec["run_id"] if "run_id" in spec else "run_"+"f"*32,spec,project_root=PROJECT)
        env=LocalNotebookEnv(PROJECT,tmp_path/"artifacts",timeout_seconds=20)
        receipt=env.submit(env.prepare(str(bundle),"run_"+"f"*32,digest))
        deadline=time.monotonic()+20
        while time.monotonic()<deadline:
            observed=env.inspect(receipt.handle)
            if observed.state!="RUNNING":break
            time.sleep(.05)
        assert observed.state=="FAILED",observed
        assert "expected preflight rejection" in (observed.detail or "")
        assert not (bundle/"output"/"result.json").exists()
    finally:
        source.unlink(missing_ok=True)

def test_local_bundle_enforces_declared_timeout_and_raw_output_limit(tmp_path):
    source=PROJECT/"agent_platform"/"workloads"/"_test_resource_bounds.py"
    source.write_text("import ctypes,os,subprocess,sys,json\nfrom pathlib import Path\ndef preflight(context):return {'passed':True,'scope':'bounded output'}\ndef run(context):\n native=ctypes.CDLL('ucrtbase')._write if os.name=='nt' else ctypes.CDLL(None).write\n payload=b'x'*1280000;native(1,payload,len(payload))\n subprocess.run([sys.executable,'-c',\"import os; os.write(1,b'y'*400000)\"],check=True)\n out=Path(context['output_dir']);out.mkdir(parents=True,exist_ok=True);(out/'report.txt').write_text('bounded');(out/'task-output.json').write_text(json.dumps({'description':'bounded'}))\n return {'measurements':{},'payload':{'description':'bounded'},'artifacts':[{'kind':'task-output','path':'task-output.json'},{'kind':'report','path':'report.txt'}]}\n",encoding="utf-8")
    try:
        run_id="run_"+"b"*32;spec=_spec(run_id,recipe="etc.processing_csv",task_subtype="Other",source_path=source.relative_to(PROJECT).as_posix(),source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),preflight=False,timeout_seconds=60,max_output_bytes=8_000_000)
        bundle,digest=create_bundle(tmp_path/"artifacts",run_id,spec,project_root=PROJECT)
        env=LocalNotebookEnv(PROJECT,tmp_path/"artifacts",timeout_seconds=120,max_output_bytes=4096)
        handle=env.prepare(str(bundle),run_id,digest);receipt=env.submit(handle)
        deadline=time.monotonic()+15
        while time.monotonic()<deadline:
            observed=env.inspect(receipt.handle)
            if observed.state!="RUNNING":break
            time.sleep(.05)
        assert observed.state=="SUCCEEDED",observed
        log=(bundle/"output"/"runner.log").read_bytes()
        assert len(log)<=4096 and b"runner output truncated at configured byte limit" in log
        timeout_run="run_"+"c"*32
        source.write_text("import os,time\ndef preflight(context):return {'passed':True,'scope':'timeout'}\ndef run(context):os.close(1);os.close(2);time.sleep(10);return {'measurements':{},'artifacts':[]}\n",encoding="utf-8")
        timeout_spec=_spec(timeout_run,recipe="etc.processing_csv",task_subtype="Other",source_path=source.relative_to(PROJECT).as_posix(),source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),preflight=False,timeout_seconds=1)
        timeout_bundle,timeout_digest=create_bundle(tmp_path/"artifacts",timeout_run,timeout_spec,project_root=PROJECT)
        timeout_env=LocalNotebookEnv(PROJECT,tmp_path/"artifacts",timeout_seconds=120)
        timeout_handle=timeout_env.prepare(str(timeout_bundle),timeout_run,timeout_digest)
        deadline_value=json.loads(timeout_handle)["deadline_epoch"]
        assert deadline_value-time.time()<=1.05
        timeout_receipt=timeout_env.submit(timeout_handle);time.sleep(1.05)
        timed_out=timeout_env.inspect(timeout_receipt.handle)
        assert timed_out.state=="TIMED_OUT",timed_out
    finally:source.unlink(missing_ok=True)

def test_generated_notebook_uses_shared_supervisor_and_effective_saved_cap(tmp_path,monkeypatch):
    from agent_platform.execution.runner import run_bundle_subprocess
    source=PROJECT/"agent_platform"/"workloads"/"_test_notebook_bounds.py"
    source.write_text("import ctypes,os,json\nfrom pathlib import Path\ndef preflight(context):return {'passed':True,'scope':'notebook bounded'}\ndef run(context):\n native=ctypes.CDLL('ucrtbase')._write if os.name=='nt' else ctypes.CDLL(None).write\n data=b'z'*500000;native(1,data,len(data))\n out=Path(context['output_dir']);out.mkdir(parents=True,exist_ok=True);(out/'report.txt').write_text('done');(out/'task-output.json').write_text(json.dumps({'description':'done'}))\n return {'measurements':{},'payload':{'description':'done'},'artifacts':[{'kind':'task-output','path':'task-output.json'},{'kind':'report','path':'report.txt'}]}\n",encoding="utf-8")
    try:
        run_id="run_"+"d"*32;spec=_spec(run_id,recipe="etc.processing_csv",task_subtype="Other",source_path=source.relative_to(PROJECT).as_posix(),source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),preflight=False,max_output_bytes=4096)
        bundle,digest=create_bundle(tmp_path/"artifacts",run_id,spec,project_root=PROJECT)
        monkeypatch.setenv("AILAB_MAX_OUTPUT_BYTES","1024")
        assert not (bundle/"harness"/"sitecustomize.py").exists()
        result=run_bundle_subprocess(bundle,digest,sys.executable,max_output_bytes=1024)
        assert result["terminal_outcome"]=="SUCCEEDED"
        log=(bundle/"output"/"runner.log").read_bytes()
        assert len(log)<=1024 and b"runner output truncated at configured byte limit" in log
        timeout_id="run_"+"d"*31+"e"
        source.write_text("import subprocess,sys,json\nfrom pathlib import Path\ndef preflight(context):return {'passed':True,'scope':'notebook timeout'}\ndef run(context):\n out=Path(context['output_dir']);out.mkdir(parents=True,exist_ok=True);child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']);(out/'child.pid').write_text(str(child.pid));(out/'report.txt').write_text('timeout report');(out/'task-output.json').write_text(json.dumps({'description':'timeout'}))\n return {'measurements':{},'payload':{'description':'timeout'},'artifacts':[{'kind':'task-output','path':'task-output.json'},{'kind':'report','path':'report.txt'}]}\n",encoding="utf-8")
        timeout_spec=_spec(timeout_id,recipe="etc.processing_csv",task_subtype="Other",source_path=source.relative_to(PROJECT).as_posix(),source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),preflight=False,timeout_seconds=1)
        timeout_bundle,timeout_digest=create_bundle(tmp_path/"artifacts",timeout_id,timeout_spec,project_root=PROJECT)
        began=time.monotonic()
        with pytest.raises(RuntimeError,match="exceeded its recorded time limit"):
            run_bundle_subprocess(timeout_bundle,timeout_digest,sys.executable)
        assert time.monotonic()-began<8
        terminal=json.loads((timeout_bundle/"output"/"completion.json").read_text(encoding="utf-8"));assert terminal["outcome"]=="TIMED_OUT"
        child_pid=int((timeout_bundle/"output"/"child.pid").read_text(encoding="utf-8"))
        if os.name=="nt":
            import ctypes
            handle=ctypes.windll.kernel32.OpenProcess(0x1000,False,child_pid)
            if handle:ctypes.windll.kernel32.CloseHandle(handle)
            assert not handle,"Standalone notebook timeout left its descendant alive"
        else:assert not Path(f"/proc/{child_pid}").exists(),"Standalone notebook timeout left its descendant alive"
    finally:source.unlink(missing_ok=True)

def test_local_telemetry_reads_latest_valid_record_after_large_history(tmp_path):
    run_id="run_"+"f"*32
    spec=_spec(run_id,config={"steps":500,"seed":0,"step_delay_seconds":0.02},preflight=False)
    bundle,digest=create_bundle(tmp_path/"artifacts",run_id,spec,project_root=PROJECT)
    telemetry=bundle/"output"/"telemetry.jsonl";telemetry.parent.mkdir(parents=True,exist_ok=True)
    telemetry.write_bytes((b"x"*180+b"\n")*500)
    env=LocalNotebookEnv(PROJECT,tmp_path/"artifacts",timeout_seconds=30);handle=env.prepare(str(bundle),run_id,digest);receipt=env.submit(handle)
    try:
        deadline=time.monotonic()+8;observed=None
        while time.monotonic()<deadline:
            observed=env.inspect(receipt.handle)
            if observed.progress is not None and observed.progress>0:break
            time.sleep(.05)
        assert observed and 0<observed.progress<1 and observed.metrics and "mse" in observed.metrics and observed.measurement_at
        cancelled=env.request_cancel(receipt.handle);assert cancelled.acknowledged and cancelled.terminal_confirmed
    finally:
        if env.inspect(receipt.handle).state=="RUNNING":env.request_cancel(receipt.handle)

def test_local_inspection_waits_for_cancellation_receipt_after_tree_exit(tmp_path):
    from threading import Event, Thread
    run_id="run_"+"7"*32
    spec=_spec(run_id,config={"steps":200,"seed":0,"step_delay_seconds":0.03},preflight=False)
    bundle,digest=create_bundle(tmp_path/"artifacts",run_id,spec,project_root=PROJECT)
    env=LocalNotebookEnv(PROJECT,tmp_path/"artifacts",timeout_seconds=30)
    receipt=env.submit(env.prepare(str(bundle),run_id,digest))
    deadline=time.monotonic()+15
    while time.monotonic()<deadline and not (bundle/"output"/"checkpoint.json").is_file():time.sleep(.025)
    assert (bundle/"output"/"checkpoint.json").is_file()
    entered,release=Event(),Event();original=env._record_cancelled
    def pause_before_receipt(value,path):
        entered.set()
        if not release.wait(10):raise TimeoutError("test did not release cancellation receipt")
        original(value,path)
    env._record_cancelled=pause_before_receipt
    cancellation=[];observation=[]
    cancel_thread=Thread(target=lambda:cancellation.append(env.request_cancel(receipt.handle)))
    inspect_thread=Thread(target=lambda:observation.append(env.inspect(receipt.handle)))
    cancel_thread.start()
    try:
        assert entered.wait(10),"cancellation did not reach the post-tree/pre-receipt boundary"
        inspect_thread.start();time.sleep(.1)
        assert inspect_thread.is_alive(),"inspect inferred loss before the durable cancellation receipt was written"
    finally:
        release.set();cancel_thread.join(10)
        if inspect_thread.ident is not None:inspect_thread.join(10)
    assert not cancel_thread.is_alive() and not inspect_thread.is_alive()
    assert cancellation and cancellation[0].terminal_confirmed
    assert observation and observation[0].state=="CANCELLED"
    assert env.collect_checkpoint(receipt.handle)["kind"]=="checkpoint"

def test_local_cancel_waits_for_exact_launch_receipt_after_final_guard(tmp_path):
    from threading import Event, Thread
    run_id="run_"+"6"*32
    spec=_spec(run_id,config={"steps":200,"seed":0,"step_delay_seconds":0.03},preflight=False)
    bundle,digest=create_bundle(tmp_path/"artifacts",run_id,spec,project_root=PROJECT)
    env=LocalNotebookEnv(PROJECT,tmp_path/"artifacts",timeout_seconds=30)
    handle=env.prepare(str(bundle),run_id,digest)
    guard_passed,release=Event(),Event();submitted=[];cancelled=[]
    def before_submit():
        guard_passed.set()
        if not release.wait(10):raise TimeoutError("test did not release final launch guard")
    submit_thread=Thread(target=lambda:submitted.append(env.submit(handle,before_submit=before_submit)))
    cancel_thread=Thread(target=lambda:cancelled.append(env.request_cancel(handle)))
    submit_thread.start()
    try:
        assert guard_passed.wait(10)
        cancel_thread.start();time.sleep(.1)
        assert cancel_thread.is_alive(),"cancel treated the guarded spawn window as a missing process"
    finally:
        release.set();submit_thread.join(10)
        if cancel_thread.ident is not None:cancel_thread.join(10)
    assert not submit_thread.is_alive() and not cancel_thread.is_alive()
    assert submitted and cancelled and cancelled[0].terminal_confirmed
    assert env.inspect(submitted[0].handle).state=="CANCELLED"

def test_failed_receipt_retains_verified_training_checkpoint(tmp_path):
    run_id="run_"+"c"*32
    spec=_spec(run_id,config={"steps":10,"seed":0,"step_delay_seconds":0},preflight=False)
    bundle,digest=create_bundle(tmp_path/"artifacts",run_id,spec,project_root=PROJECT)
    env=LocalNotebookEnv(PROJECT,tmp_path/"artifacts",timeout_seconds=30)
    receipt=env.submit(env.prepare(str(bundle),run_id,digest));deadline=time.monotonic()+15
    while time.monotonic()<deadline:
        observed=env.inspect(receipt.handle)
        if observed.state!="RUNNING":break
        time.sleep(.05)
    assert observed.state=="SUCCEEDED",observed
    completion=bundle/"output"/"completion.json"
    terminal=json.loads(completion.read_text(encoding="utf-8"));terminal["outcome"]="FAILED";terminal["error"]="injected post-checkpoint failure"
    completion.write_text(json.dumps(terminal),encoding="utf-8")
    checkpoint=env.collect_checkpoint(receipt.handle)
    assert checkpoint["kind"]=="checkpoint" and checkpoint["size_bytes"]>0
    assert hashlib.sha256((bundle/checkpoint["path"]).read_bytes()).hexdigest()==checkpoint["sha256"]

def test_stale_submission_claim_cannot_commit_success(platform):
    platform.scheduler.stop()
    ws=platform.workspaces.create(name="Lease test",slug="lease-test",actor_id=platform.settings.local_user)
    runtime=platform.workspace(ws.id)
    exp=runtime.experiments.create(workspace_id=ws.id,name="Pinned CPU sample",objective="verify claim fencing",actor_id=platform.settings.local_user)
    runtime.experiments.attach_code(exp.id,code_ref="local:training.linear_synthetic",notebook_path=None,actor_id=platform.settings.local_user)
    spec=_spec("run_"+"9"*32,workspace_id=ws.id,experiment_id=exp.id)
    run=Run(workspace_id=ws.id,experiment_id=exp.id,provider="local",requested_by=platform.settings.local_user,spec_snapshot={"execution_spec":spec})
    run.transition(RunStatus.QUEUED);runtime.run_repository.save(run)
    job=runtime.jobs.enqueue("run.submit",{"run_id":run.id,"execution_spec":spec})
    claimed=runtime.jobs.dequeue(kind="run.submit",require_execution=True);assert claimed and claimed.id==job.id
    run=runtime.runs.require(run.id);run.transition(RunStatus.STARTING);runtime.run_repository.save(run)
    run=runtime.runs.require(run.id);run.transition(RunStatus.RUNNING);runtime.run_repository.save(run)
    bundle,digest=create_bundle(platform.catalog.data_dir/"artifacts",run.id,spec,project_root=PROJECT)
    handle=platform.notebook_env.prepare(str(bundle),run.id,digest);receipt=platform.notebook_env.submit(handle)
    deadline=time.monotonic()+20
    while time.monotonic()<deadline:
        observed=platform.notebook_env.inspect(receipt.handle)
        if observed.state!="RUNNING":break
        time.sleep(.05)
    assert observed.state=="SUCCEEDED",observed
    runtime.workbench.save_execution(run.id,"RUNNING",handle,manifest_sha256=digest,bundle_ref=str(bundle))
    runtime.jobs.quarantine_submission(run.id,"Test replacement owner quarantines stale claim")
    runtime.execution.monitor(run.id,handle,claimed,digest,str(bundle))
    assert runtime.runs.require(run.id).status==RunStatus.RUNNING
    assert runtime.jobs.dequeue(kind="run.submit",require_execution=True) is None


def test_verified_remote_terminal_settles_submit_and_recollection_is_idempotent(platform,tmp_path):
    from datetime import datetime,timezone
    from agent_platform.ports.notebook_env import LogDelta,MonitorPolicy,OutputManifest,RunObservation
    from agent_platform.domain.enums import RunStatus
    platform.scheduler.stop()
    ws=platform.workspaces.create(name="Remote terminal",slug="remote-terminal",actor_id=platform.settings.local_user)
    runtime=platform.workspace(ws.id)
    run_id="run_"+"f"*32
    spec={"evaluation":{"metric":"mse"}}
    experiment=runtime.experiments.create(workspace_id=ws.id,name="Exact remote",objective="reconcile terminal evidence",actor_id=platform.settings.local_user)
    run=Run(id=run_id,workspace_id=ws.id,experiment_id=experiment.id,provider="kaggle",
        requested_by=platform.settings.local_user,spec_snapshot={"execution_spec":spec},
        error_message="A prior SAVE response was ambiguous")
    run.transition(RunStatus.QUEUED);run.transition(RunStatus.SUBMISSION_UNCERTAIN)
    runtime.run_repository.save(run)
    runtime.jobs.enqueue("run.submit",{"run_id":run_id})
    claim=runtime.jobs.dequeue(kind="run.submit");assert claim
    runtime.jobs.fail(claim,"ambiguous provider reply",retry=False)
    handle='{"adapter":"fixture-exact-kaggle-handle"}'
    manifest_sha="a"*64;bundle_ref=str(tmp_path/"bundle")
    runtime.workbench.save_execution(run_id,"SUBMISSION_UNCERTAIN",handle,
        manifest_sha256=manifest_sha,bundle_ref=bundle_ref)
    class ExactCompletedEnv:
        def monitor_policy(self,_handle):return MonitorPolicy(detached=True,initial_poll_seconds=3,maximum_poll_seconds=30)
        def pull_logs(self,_handle,cursor,limit,*,final=False):
            return LogDelta("fixture:v1:s9",cursor,(),False,datetime.now(timezone.utc))
        def inspect(self,_handle):return RunObservation("SUCCEEDED",datetime.now(timezone.utc))
        def collect(self,_handle):return OutputManifest(run_id,{"measurements":{"mse":1.25}},(
            {"kind":"report","path":"output/report.md","sha256":"b"*64,"size_bytes":7},))
    runtime.execution.notebook_env=ExactCompletedEnv()
    add_artifact=runtime.workbench.add_artifact
    def fail_after_artifact(*args,**kwargs):
        add_artifact(*args,**kwargs)
        raise RuntimeError("Injected evidence transaction failure")
    runtime.workbench.add_artifact=fail_after_artifact
    import pytest
    with pytest.raises(RuntimeError,match="Injected evidence transaction failure"):
        runtime.execution.monitor(run_id,handle,None,manifest_sha,bundle_ref)
    runtime.workbench.add_artifact=add_artifact
    assert runtime.runs.require(run_id).status==RunStatus.SUBMISSION_UNCERTAIN
    assert runtime.runs.require(run_id).error_message=="A prior SAVE response was ambiguous"
    with runtime.session.connection() as db:
        row=db.execute("SELECT state,attempts FROM jobs WHERE kind='run.submit' AND json_extract(payload,'$.run_id')=?",(run_id,)).fetchone()
    assert tuple(row)==("failed",1)
    assert not any(event.event_type=="run.succeeded" for event in runtime.events.list(ws.id,aggregate_id=run_id))
    assert runtime.workbench.artifacts(run_id,0,100)==[]

    runtime.execution.monitor(run_id,handle,None,manifest_sha,bundle_ref)
    assert runtime.runs.require(run_id).status==RunStatus.SUCCEEDED
    assert runtime.runs.require(run_id).error_message is None
    assert runtime.workbench.artifacts(run_id,0,100)[0]["relative_path"]=="output/report.md"
    with runtime.session.connection() as db:
        row=db.execute("SELECT state,attempts FROM jobs WHERE kind='run.submit' AND json_extract(payload,'$.run_id')=?",(run_id,)).fetchone()
    assert tuple(row)==("done",1)
    runtime.execution.monitor(run_id,handle,None,manifest_sha,bundle_ref)
    assert len([event for event in runtime.events.list(ws.id,aggregate_id=run_id)
                if event.event_type=="run.succeeded"])==1
    assert len(runtime.workbench.artifacts(run_id,0,100))==1
    with runtime.session.connection() as db:
        row=db.execute("SELECT state,attempts FROM jobs WHERE kind='run.submit' AND json_extract(payload,'$.run_id')=?",(run_id,)).fetchone()
    assert tuple(row)==("done",1)

def test_late_success_observation_cannot_overwrite_failed_terminal_run(platform,tmp_path):
    from datetime import datetime,timezone
    from agent_platform.ports.notebook_env import LogDelta,MonitorPolicy,OutputManifest,RunObservation
    platform.scheduler.stop()
    ws=platform.workspaces.create(name="Contradictory terminal",slug="contradictory-terminal",actor_id=platform.settings.local_user)
    runtime=platform.workspace(ws.id);run_id="run_"+"e"*32
    experiment=runtime.experiments.create(workspace_id=ws.id,name="Terminal guard",objective="keep terminal outcome immutable",actor_id=platform.settings.local_user)
    run=Run(id=run_id,workspace_id=ws.id,experiment_id=experiment.id,provider="kaggle",requested_by=platform.settings.local_user,
        spec_snapshot={"execution_spec":{"evaluation":{"metric":"mse"}}})
    run.transition(RunStatus.QUEUED);run.transition(RunStatus.STARTING);run.transition(RunStatus.RUNNING);run.transition(RunStatus.FAILED,error="Verified failure")
    runtime.run_repository.save(run)
    runtime.jobs.enqueue("run.submit",{"run_id":run_id});claim=runtime.jobs.dequeue(kind="run.submit");assert claim
    runtime.jobs.fail(claim,"failed attempt",retry=False)
    handle='{"adapter":"fixture-exact-handle"}';manifest_sha="c"*64;bundle_ref=str(tmp_path/"bundle")
    runtime.workbench.save_execution(run_id,"FAILED",handle,manifest_sha256=manifest_sha,bundle_ref=bundle_ref)
    class ContradictorySuccessEnv:
        def monitor_policy(self,_handle):return MonitorPolicy(detached=True)
        def pull_logs(self,_handle,cursor,limit,*,final=False):return LogDelta("g1",cursor,(),False,datetime.now(timezone.utc))
        def inspect(self,_handle):return RunObservation("SUCCEEDED",datetime.now(timezone.utc))
        def collect(self,_handle):return OutputManifest(run_id,{"measurements":{"mse":0.0}},())
    runtime.execution.notebook_env=ContradictorySuccessEnv()
    runtime.execution.monitor(run_id,handle,claim,manifest_sha,bundle_ref)
    assert runtime.runs.require(run_id).status==RunStatus.FAILED
    assert runtime.runs.require(run_id).error_message=="Verified failure"
    assert runtime.workbench.execution(run_id).state=="FAILED"
    assert not any(event.event_type=="run.succeeded" for event in runtime.events.list(ws.id,aggregate_id=run_id))
    with runtime.session.connection() as db:
        row=db.execute("SELECT state,attempts FROM jobs WHERE kind='run.submit' AND json_extract(payload,'$.run_id')=?",(run_id,)).fetchone()
    assert tuple(row)==("failed",1)

@pytest.mark.parametrize("provider_state,expected",[("CANCELLED",RunStatus.CANCELLED),("FAILED",RunStatus.FAILED),("SUCCEEDED",RunStatus.SUCCEEDED)])
def test_exact_remote_terminal_status_survives_log_transport_failure(platform,tmp_path,provider_state,expected):
    from datetime import datetime,timezone
    from agent_platform.ports.notebook_env import MonitorPolicy,OutputManifest,RunObservation
    platform.scheduler.stop()
    ws=platform.workspaces.create(name=f"Log outage {provider_state}",slug=f"log-outage-{provider_state.lower()}",actor_id=platform.settings.local_user)
    runtime=platform.workspace(ws.id);run_id="run_"+hashlib.sha256(provider_state.encode()).hexdigest()[:32]
    experiment=runtime.experiments.create(workspace_id=ws.id,name="Exact terminal",objective="terminal status survives log outage",actor_id=platform.settings.local_user)
    run=Run(id=run_id,workspace_id=ws.id,experiment_id=experiment.id,provider="kaggle",requested_by=platform.settings.local_user,
        spec_snapshot={"execution_spec":{"evaluation":{"metric":"mse"}}})
    run.transition(RunStatus.QUEUED);run.transition(RunStatus.STARTING);run.transition(RunStatus.RUNNING);runtime.run_repository.save(run)
    runtime.jobs.enqueue("run.submit",{"run_id":run_id});claim=runtime.jobs.dequeue(kind="run.submit");assert claim
    runtime.jobs.fail(claim,"ambiguous saved submit",retry=False)
    handle='{"adapter":"fixture-terminal"}';manifest_sha="d"*64;bundle_ref=str(tmp_path/provider_state)
    runtime.workbench.save_execution(run_id,"RUNNING",handle,manifest_sha256=manifest_sha,bundle_ref=bundle_ref)
    class LogUnavailableEnv:
        def monitor_policy(self,_handle):return MonitorPolicy(detached=True)
        def pull_logs(self,*_args,**_kwargs):raise TimeoutError("injected log outage")
        def inspect(self,_handle):return RunObservation(provider_state,datetime.now(timezone.utc))
        def collect(self,_handle):return OutputManifest(run_id,{"measurements":{"mse":1.0}},())
        def collect_checkpoint(self,_handle):return None
    runtime.execution.notebook_env=LogUnavailableEnv()
    runtime.execution.monitor(run_id,handle,None,manifest_sha,bundle_ref)
    assert runtime.runs.require(run_id).status==expected
    assert runtime.workbench.execution(run_id).state==expected.value
    terminal_event={RunStatus.CANCELLED:"run.cancelled",RunStatus.FAILED:"run.failed",RunStatus.SUCCEEDED:"run.succeeded"}[expected]
    count=sum(event.event_type==terminal_event for event in runtime.events.list(ws.id,aggregate_id=run_id))
    assert count==1
    runtime.execution.monitor(run_id,handle,None,manifest_sha,bundle_ref)
    assert runtime.runs.require(run_id).status==expected
    assert sum(event.event_type==terminal_event for event in runtime.events.list(ws.id,aggregate_id=run_id))==1
    with runtime.session.connection() as db:
        job=db.execute("SELECT state,attempts FROM jobs WHERE kind='run.submit' AND json_extract(payload,'$.run_id')=?",(run_id,)).fetchone()
    assert tuple(job)==("done",1)

@pytest.mark.parametrize("expiry_stage",["preparation","environment_install","bundle_recording","before_launch"])
def test_expired_submit_claim_never_crosses_local_launch_boundary(platform,expiry_stage):
    from datetime import datetime, timedelta, timezone

    platform.scheduler.stop()
    ws=platform.workspaces.create(name=f"Lease {expiry_stage}",slug=f"lease-{expiry_stage}",actor_id=platform.settings.local_user)
    runtime=platform.workspace(ws.id)
    exp=runtime.experiments.create(workspace_id=ws.id,name="Pinned CPU sample",objective="verify expiry fencing",actor_id=platform.settings.local_user)
    runtime.experiments.attach_code(exp.id,code_ref="local:training.linear_synthetic",notebook_path=None,actor_id=platform.settings.local_user)
    run_id="run_"+hashlib.sha256(exp.id.encode()).hexdigest()[:32]
    spec=_spec(run_id,workspace_id=ws.id,experiment_id=exp.id)
    run=Run(workspace_id=ws.id,experiment_id=exp.id,provider="local",requested_by=platform.settings.local_user,spec_snapshot={"execution_spec":spec})
    run.transition(RunStatus.QUEUED);runtime.run_repository.save(run)
    runtime.jobs.lease_seconds=(.04 if expiry_stage in {"preparation","environment_install"}
                               else 30 if expiry_stage=="before_launch" else .5)
    runtime.jobs.enqueue("run.submit",{"run_id":run.id,"execution_spec":spec})
    claimed=runtime.jobs.dequeue(kind="run.submit",require_execution=True);assert claimed
    original_create=runtime.execution.bundles.create
    original_add=runtime.workbench.add_artifact
    original_prepare=runtime.execution.notebook_env.prepare
    if expiry_stage=="preparation":
        def slow_create(*args,**kwargs):
            value=original_create(*args,**kwargs);time.sleep(.08);return value
        runtime.execution.bundles.create=slow_create
    elif expiry_stage=="environment_install":
        def slow_prepare(*args,**kwargs):
            value=original_prepare(*args,**kwargs);time.sleep(.08);return value
        runtime.execution.notebook_env.prepare=slow_prepare
    elif expiry_stage=="bundle_recording":
        def slow_add(*args,**kwargs):
            value=original_add(*args,**kwargs);time.sleep(.65);return value
        runtime.workbench.add_artifact=slow_add
    else:
        original_publish=runtime.events.publish
        starting_events=[]
        def slow_starting_event(event):
            value=original_publish(event)
            if event.event_type=="run.starting":
                starting_events.append(event.event_type)
                expired=(datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat(timespec="microseconds")
                with runtime.session.connection() as connection:
                    updated=connection.execute(
                        "UPDATE jobs SET leased_until=? WHERE id=? AND state='running' AND lease_token=? AND leased_until>?",
                        (expired,claimed.id,claimed.lease_token,datetime.now(timezone.utc).isoformat(timespec="microseconds")),
                    )
                    assert updated.rowcount==1
            return value
        runtime.events.publish=slow_starting_event
    submitted=[]
    def guarded_submit(handle,*,before_submit=None):
        assert before_submit is not None
        before_submit()
        submitted.append(handle)
    runtime.execution.notebook_env.submit=guarded_submit
    runtime.execution.execute_submission(claimed)
    assert not submitted
    current=runtime.runs.require(run.id)
    if expiry_stage in {"preparation","environment_install","bundle_recording"}:
        assert current.status==RunStatus.QUEUED
    else:
        assert starting_events==["run.starting"]
        assert current.status==RunStatus.STARTING
        with runtime.session.connection() as connection:
            claim=connection.execute("SELECT attempts,lease_token FROM jobs WHERE id=?",(claimed.id,)).fetchone()
        assert claim["attempts"]==claimed.attempts and claim["lease_token"]==claimed.lease_token
    assert runtime.jobs.expired_submission_run_ids()==[run.id]

@pytest.mark.parametrize("during_prepare",["cancel","quarantine"])
def test_cancel_or_lost_claim_during_environment_install_never_launches(platform,during_prepare):
    platform.scheduler.stop()
    ws=platform.workspaces.create(name=f"Install {during_prepare}",slug=f"install-{during_prepare}",actor_id=platform.settings.local_user)
    runtime=platform.workspace(ws.id)
    exp=runtime.experiments.create(workspace_id=ws.id,name="Pinned CPU sample",objective="fence environment preparation",actor_id=platform.settings.local_user)
    runtime.experiments.attach_code(exp.id,code_ref="local:training.linear_synthetic",notebook_path=None,actor_id=platform.settings.local_user)
    run_id="run_"+hashlib.sha256(exp.id.encode()).hexdigest()[:32]
    spec=_spec(run_id,workspace_id=ws.id,experiment_id=exp.id)
    run=Run(workspace_id=ws.id,experiment_id=exp.id,provider="local",requested_by=platform.settings.local_user,spec_snapshot={"execution_spec":spec})
    run.transition(RunStatus.QUEUED);runtime.run_repository.save(run)
    runtime.jobs.enqueue("run.submit",{"run_id":run.id,"execution_spec":spec})
    claimed=runtime.jobs.dequeue(kind="run.submit",require_execution=True);assert claimed
    original_prepare=runtime.execution.notebook_env.prepare
    def cancel_or_quarantine_after_install(*args,**kwargs):
        handle=original_prepare(*args,**kwargs)
        current=runtime.runs.require(run.id)
        if during_prepare=="cancel":
            current.transition(RunStatus.CANCEL_REQUESTED);runtime.run_repository.save(current)
        else:
            runtime.jobs.quarantine_submission(run.id,"claim expired during environment installation")
        return handle
    runtime.execution.notebook_env.prepare=cancel_or_quarantine_after_install
    launched=[]
    runtime.execution.notebook_env.submit=lambda handle: launched.append(handle)
    runtime.execution.execute_submission(claimed)
    assert launched==[]
    current=runtime.runs.require(run.id)
    if during_prepare=="cancel":
        assert current.status==RunStatus.CANCELLED
        assert runtime.workbench.execution(run.id).state=="CANCELLED"
        assert {item["kind"] for item in runtime.workbench.artifacts(run.id)} >= {"bundle","notebook","source","config"}
    else:
        assert current.status==RunStatus.QUEUED
        assert runtime.jobs.dequeue(kind="run.submit",require_execution=True) is None

@pytest.mark.parametrize("outcome",["cancel_before_send","cancel_during_ambiguous_send"])
def test_kaggle_launch_boundary_distinguishes_unsent_cancel_from_ambiguous_save(platform,outcome):
    from threading import Event,Thread
    from datetime import datetime,timezone
    from agent_platform.ports.notebook_env import LaunchReceipt

    platform.scheduler.stop()
    identity_ready=Event();continue_submit=Event();save_sent=Event();save_response=Event();state={"saves":0}
    class BoundaryKaggle:
        def prepare(self,bundle_ref,run_id,manifest_sha256,context=None):return "opaque-attempt"
        def monitor_policy(self,handle):
            from agent_platform.ports.notebook_env import MonitorPolicy
            return MonitorPolicy(detached=True)
        def submit(self,handle,*,before_submit=None):
            # Model the potentially slow identity/package/policy work before
            # the final durable fence, then the single mutating SAVE boundary.
            identity_ready.set()
            assert continue_submit.wait(5)
            if before_submit:before_submit()
            state["saves"]+=1;save_sent.set()
            if outcome=="cancel_during_ambiguous_send":
                assert save_response.wait(5)
                raise TimeoutError("SAVE response was lost after transmission")
            return LaunchReceipt(run_id,"opaque-attempt",datetime.now(timezone.utc))

    platform.notebook_env=BoundaryKaggle()
    ws=platform.workspaces.create(name=f"Boundary {outcome}",slug=f"boundary-{outcome}",actor_id=platform.settings.local_user)
    runtime=platform.workspace(ws.id)
    exp=runtime.experiments.create(workspace_id=ws.id,name="Pinned remote",objective="verify launch fencing",actor_id=platform.settings.local_user)
    runtime.experiments.attach_code(exp.id,code_ref="fixture:remote",notebook_path=None,actor_id=platform.settings.local_user)
    run_id="run_"+hashlib.sha256(outcome.encode()).hexdigest()[:32]
    spec=_spec(run_id,workspace_id=ws.id,experiment_id=exp.id,account_username="alice",target_runtime={"provider":"kaggle","python":"3.12"})
    run=Run(workspace_id=ws.id,experiment_id=exp.id,provider="kaggle",account_ref="alice.txt",
            requested_by=platform.settings.local_user,spec_snapshot={"execution_spec":spec})
    run.transition(RunStatus.QUEUED);runtime.run_repository.save(run)
    runtime.jobs.enqueue("run.submit",{"run_id":run.id,"execution_spec":spec})
    claimed=runtime.jobs.dequeue(kind="run.submit",require_execution=True);assert claimed
    worker=Thread(target=runtime.execution.execute_submission,args=(claimed,),daemon=True);worker.start()
    try:
        assert identity_ready.wait(10)
        if outcome=="cancel_during_ambiguous_send":
            # Let the final guard pass and prove SAVE was crossed before the
            # response blocks. Cancellation cannot make this FAILED or safe
            # to submit again because the external outcome is now ambiguous.
            continue_submit.set();assert save_sent.wait(10)
            runtime.runs.request_cancel(run.id,actor_id=platform.settings.local_user)
            save_response.set()
        else:
            runtime.runs.request_cancel(run.id,actor_id=platform.settings.local_user)
            continue_submit.set()
        worker.join(10);assert not worker.is_alive()
        current=runtime.runs.require(run.id)
        if outcome=="cancel_before_send":
            assert current.status==RunStatus.CANCELLED
            assert state["saves"]==0
            assert runtime.workbench.execution(run.id).state=="CANCELLED"
        else:
            assert current.status==RunStatus.SUBMISSION_UNCERTAIN
            assert current.status!=RunStatus.FAILED
            assert state["saves"]==1
    finally:
        continue_submit.set()
        save_response.set()
        worker.join(5)

def test_failed_prelaunch_prepare_retains_pinned_code_and_configuration(platform):
    platform.scheduler.stop()
    ws=platform.workspaces.create(name="Prepare failure",slug="prepare-failure",actor_id=platform.settings.local_user)
    runtime=platform.workspace(ws.id)
    exp=runtime.experiments.create(workspace_id=ws.id,name="Pinned before failure",objective="retain reviewable source",actor_id=platform.settings.local_user)
    runtime.experiments.attach_code(exp.id,code_ref="local:training.linear_synthetic",notebook_path=None,actor_id=platform.settings.local_user)
    run_id="run_"+hashlib.sha256(exp.id.encode()).hexdigest()[:32];spec=_spec(run_id,workspace_id=ws.id,experiment_id=exp.id)
    run=Run(workspace_id=ws.id,experiment_id=exp.id,provider="local",requested_by=platform.settings.local_user,spec_snapshot={"execution_spec":spec})
    run.transition(RunStatus.QUEUED);runtime.run_repository.save(run)
    runtime.jobs.enqueue("run.submit",{"run_id":run.id,"execution_spec":spec});claimed=runtime.jobs.dequeue(kind="run.submit",require_execution=True);assert claimed
    runtime.execution.notebook_env.prepare=lambda *args,**kwargs: (_ for _ in ()).throw(RuntimeError("prelaunch preparation failed"))
    launched=[];runtime.execution.notebook_env.submit=lambda handle:launched.append(handle)
    runtime.execution.execute_submission(claimed)
    assert runtime.runs.require(run.id).status==RunStatus.FAILED and not launched
    artifacts=runtime.workbench.artifacts(run.id)
    assert {item["kind"] for item in artifacts} >= {"bundle","notebook","source","config"}

def test_platform_restart_reattaches_same_live_local_attempt(tmp_path):
    source=PROJECT/"agent_platform"/"workloads"/"_test_restart_workload.py"
    source.write_text("import json, time\ndef preflight(context):\n    return {'passed': True, 'scope': 'restart test'}\ndef run(context):\n    time.sleep(3.0)\n    out=context['output_dir']; out.mkdir(parents=True, exist_ok=True)\n    p=out/'model.json'; p.write_text(json.dumps({'weight': 1.0}))\n    return {'measurements': {'mse': 0.25}, 'artifacts': [{'kind': 'model', 'path': 'model.json'}]}\n",encoding="utf-8")
    settings=Settings(catalog_path=tmp_path/"catalog.sqlite3")
    first=Platform(settings);second=None
    try:
        first.initialize();ws=first.workspaces.create(name="Restart",slug="restart",actor_id=settings.local_user)
        runtime=first.workspace(ws.id);exp=runtime.experiments.create(workspace_id=ws.id,name="Live restart",objective="preserve exact execution",actor_id=settings.local_user)
        runtime.experiments.attach_code(exp.id,code_ref="local:restart-test",notebook_path=None,actor_id=settings.local_user)
        source_ref=source.relative_to(PROJECT).as_posix();run_id="run_"+"3"*32
        spec=_spec(run_id,source_path=source_ref,source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),workspace_id=ws.id,experiment_id=exp.id)
        run=runtime.runs.launch(exp.id,provider="local",actor_id=settings.local_user,request_key="restart-test",execution_spec=spec)
        deadline=time.monotonic()+15;record=None
        while time.monotonic()<deadline:
            current=runtime.runs.require(run.id);record=runtime.workbench.execution(run.id)
            if current.status==RunStatus.RUNNING and record and first.notebook_env.inspect(record.handle).state=="RUNNING":break
            time.sleep(.05)
        assert record and runtime.runs.require(run.id).status==RunStatus.RUNNING
        assert first.notebook_env.inspect(record.handle).state=="RUNNING"
        first.close()
        second=Platform(settings);second.initialize();runtime2=second.workspace(ws.id)
        deadline=time.monotonic()+15
        while time.monotonic()<deadline and runtime2.runs.require(run.id).status not in {RunStatus.SUCCEEDED,RunStatus.FAILED,RunStatus.SUBMISSION_UNCERTAIN}:time.sleep(.05)
        assert runtime2.runs.require(run.id).status==RunStatus.SUCCEEDED
        assert runtime2.runs.require(run.id).metrics["mse"]==0.25
        assert runtime2.jobs.expired_submission_run_ids()==[]
        assert any(item["kind"]=="model" for item in runtime2.workbench.artifacts(run.id))
    finally:
        if second is not None:second.close()
        else:first.close()
        source.unlink(missing_ok=True)

def test_durable_cancel_job_acknowledges_without_marking_run_terminal(tmp_path):
    source=PROJECT/"agent_platform"/"workloads"/"_test_cancel_workload.py"
    source.write_text("import time,json\ndef preflight(context): return {'passed': True, 'scope': 'cancel'}\ndef run(context):\n time.sleep(2.0)\n out=context['output_dir']; out.mkdir(parents=True, exist_ok=True)\n p=out/'report.txt'; p.write_text('complete');(out/'task-output.json').write_text(json.dumps({'description':'cancel test'}))\n return {'measurements': {}, 'payload':{'description':'cancel test'}, 'artifacts': [{'kind':'task-output','path':'task-output.json'},{'kind':'report','path':'report.txt'}]}\n",encoding="utf-8")
    settings=Settings(catalog_path=tmp_path/"catalog.sqlite3");platform=Platform(settings)
    try:
        platform.initialize();ws=platform.workspaces.create(name="Cancel",slug="cancel",actor_id=settings.local_user);rt=platform.workspace(ws.id)
        exp=rt.experiments.create(workspace_id=ws.id,name="Cancelable",objective="verify cancellation",actor_id=settings.local_user)
        rt.experiments.attach_code(exp.id,code_ref="local:cancel",notebook_path=None,actor_id=settings.local_user)
        spec=_spec("run_"+"4"*32,recipe="etc.processing_csv",source_path=source.relative_to(PROJECT).as_posix(),source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),workspace_id=ws.id,experiment_id=exp.id,task_subtype="Other")
        spec["evaluation"]={};spec["preflight"]=False
        run=rt.runs.launch(exp.id,provider="local",actor_id=settings.local_user,request_key="cancel-live",execution_spec=spec)
        deadline=time.monotonic()+15;record=None
        while time.monotonic()<deadline:
            run=rt.runs.require(run.id);record=rt.workbench.execution(run.id)
            if run.status==RunStatus.RUNNING and record and platform.notebook_env.inspect(record.handle).state=="RUNNING":break
            time.sleep(.03)
        assert run.status==RunStatus.RUNNING and record
        rt.runs.request_cancel(run.id,actor_id=settings.local_user)
        cancel_job=rt.jobs.dequeue(kind="run.cancel");assert cancel_job
        rt.execution.process_cancel(cancel_job)
        assert rt.runs.require(run.id).status==RunStatus.CANCEL_REQUESTED
        deadline=time.monotonic()+15
        while time.monotonic()<deadline and rt.runs.require(run.id).status==RunStatus.CANCEL_REQUESTED:time.sleep(.05)
        assert rt.runs.require(run.id).status==RunStatus.CANCELLED
        assert rt.jobs.dequeue(kind="run.cancel") is None
    finally:
        platform.close();source.unlink(missing_ok=True)

def test_api_uses_saved_etc_subtype_and_preflight_when_launch_options_are_omitted(platform):
    platform.scheduler.stop()
    with TestClient(create_app(platform=platform),base_url="http://127.0.0.1",client=("127.0.0.1",50017)) as client:
        ws=client.post("/v1/workspaces",json={"name":"Saved defaults","slug":"saved-defaults"}).json()
        base=f"/v1/workspaces/{ws['id']}";runtime=platform.workspace(ws["id"])
        for index,subtype in enumerate(("EDA","Testing","Other")):
            exp=client.post(base+"/experiments",json={"name":subtype,"objective":"preserve saved ETC options","code_ref":"local","config":{"recipe":"etc.processing_csv","task_subtype":subtype,"run_config":{"task_subtype":subtype,"preflight":False}}}).json()
            launched=client.post(base+f"/experiments/{exp['id']}/runs",headers={"Idempotency-Key":f"saved-{index}"},json={"provider":"local"})
            assert launched.status_code==202,launched.text
            spec=launched.json()["spec_snapshot"]["execution_spec"]
            assert spec["notebook_type"]=="ETC" and spec["task_subtype"]==subtype
            assert spec["preflight"] is False
        exp=client.post(base+"/experiments",json={"name":"Override","objective":"explicit options win","code_ref":"local","config":{"recipe":"etc.processing_csv","run_config":{"task_subtype":"EDA","preflight":False}}}).json()
        overridden=client.post(base+f"/experiments/{exp['id']}/runs",json={"provider":"local","task_subtype":"Testing","preflight":True})
        assert overridden.status_code==202,overridden.text
        spec=overridden.json()["spec_snapshot"]["execution_spec"]
        assert spec["notebook_type"]=="ETC" and spec["task_subtype"]=="Testing" and spec["preflight"] is True
        incompatible=client.post(base+f"/experiments/{exp['id']}/runs",json={"provider":"local","task_subtype":"Training"})
        assert incompatible.status_code==422

@pytest.mark.parametrize(("subtype","payload","error_field"),[
    ("EDA",{"rows":"4","minimum":1.0,"maximum":4.0,"mean":2.5},"rows"),
    ("Processing",{"rows":4,"synthetic":1},"synthetic"),
    ("Testing",{"checks_passed":True,"checks_failed":0},"checks_passed"),
    ("Other",{"description":None},"description"),
])
def test_local_runner_rejects_malformed_etc_payload_types(tmp_path,subtype,payload,error_field):
    source=PROJECT/"agent_platform"/"workloads"/"_test_bad_etc_payload.py"
    artifact_kinds={"EDA":["summary","report"],"Processing":["dataset","summary","report"],"Testing":["test-results","report"],"Other":["task-output","report"]}[subtype]
    source.write_text(
        "from pathlib import Path\n"
        "def preflight(context): return {'passed': True, 'scope': 'payload contract'}\n"
        "def run(context):\n"
        f" out=Path(context['output_dir']);out.mkdir(parents=True,exist_ok=True);kinds={artifact_kinds!r};payload={payload!r}\n"
        " artifacts=[]\n"
        " for kind in kinds:\n"
        "  path=kind+'.json';(out/path).write_text('{}');artifacts.append({'kind':kind,'path':path})\n"
        " return {'measurements':{},'payload':payload,'artifacts':artifacts}\n",encoding="utf-8")
    try:
        run_id="run_"+hashlib.sha256(subtype.encode()).hexdigest()[:32]
        spec=_spec(run_id,recipe="etc.processing_csv",task_subtype=subtype,source_path=source.relative_to(PROJECT).as_posix(),source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),preflight=False)
        bundle,digest=create_bundle(tmp_path/"artifacts",run_id,spec,project_root=PROJECT)
        with pytest.raises(ValueError,match=error_field):execute_bundle(bundle,digest)
    finally:source.unlink(missing_ok=True)

def test_unacknowledged_cancel_feedback_does_not_claim_adapter_acceptance():
    from contextlib import nullcontext
    class Jobs:
        def renew(self,job):pass
        def ack(self,job):pass
        def fail(self,job,error,retry=False):pass
    class Runs:
        def get(self,run_id):return type("Run",(),{"status":RunStatus.CANCEL_REQUESTED})()
    class Evidence:
        messages=[]
        def execution(self,run_id):return type("Execution",(),{"handle":"opaque-handle"})()
        def append_log(self,run_id,message):self.messages.append(message)
        def cancel_operation_state(self,run_id):return None
        def begin_cancel_operation(self,run_id):return "INTENT",True
        def finish_cancel_operation(self,run_id,state,detail=""):return True
    class Adapter:
        def request_cancel(self,handle):return CancellationReceipt(False,False)
    service=object.__new__(RunExecutionService);service.jobs=Jobs();service.runs=Runs();service.evidence=Evidence();service.notebook_env=Adapter();service.uow=type("Uow",(),{"transaction":staticmethod(nullcontext)})()
    service.process_cancel(type("Job",(),{"payload":{"run_id":"run_test"}})())
    assert service.evidence.messages==["Cancellation was not confirmed; exact provider status is still being checked."]

def test_declared_training_module_uses_pinned_generic_result_contract(tmp_path):
    source=PROJECT/"agent_platform"/"workloads"/"_test_generic_training.py"
    helper=PROJECT/"agent_platform"/"workloads"/"_test_generic_helper.py"
    helper.write_text("ACCURACY = 0.75\n",encoding="utf-8")
    source.write_text("from _test_generic_helper import ACCURACY\ndef preflight(context): return {'passed': True, 'scope': 'two records'}\ndef run(context):\n out=context['output_dir']; out.mkdir(parents=True,exist_ok=True)\n p=out/'report.json'; p.write_text('{\\\"ok\\\":true}')\n return {'measurements': {'accuracy': ACCURACY}, 'artifacts': [{'kind':'report','path':'report.json'}]}\n",encoding="utf-8")
    try:
        spec=_spec("run_"+"6"*32,recipe="training.customer_score",source_path=source.relative_to(PROJECT).as_posix(),source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),source_files=[helper.relative_to(PROJECT).as_posix()],source_hashes={helper.relative_to(PROJECT).as_posix():hashlib.sha256(helper.read_bytes()).hexdigest()},task_subtype="Training")
        spec["evaluation"]={"schema":"classification-v1","version":"1","metric":"accuracy","direction":"maximize","dataset":"local fixture","split":"holdout","scope":"two records","seed":17,"synthetic_data_policy":"declared fixture only"}
        bundle,digest=create_bundle(tmp_path/"artifacts","run_"+"6"*32,spec,project_root=PROJECT)
        assert load_verified(bundle,digest)["recipe"]=="training.customer_score"
        result=execute_bundle(bundle,digest)
        assert result["measurements"]=={"accuracy":0.75}
        assert validate_result(bundle/"output"/"result.json",digest)["task_kind"]=="Training"
        (bundle/"source"/helper.name).write_text("ACCURACY = 0.9\n",encoding="utf-8")
        with pytest.raises(ValueError,match="module.*changed"):
            load_verified(bundle,digest)
    finally:source.unlink(missing_ok=True);helper.unlink(missing_ok=True)

@pytest.mark.parametrize("csv_text",["value\n7\n","other\n1\n2\n3\n","value\n1\nbad\n3\n"])
def test_processing_preflight_uses_pinned_input_and_blocks_main(tmp_path,csv_text):
    data_dir=PROJECT/"agent_platform"/"data";data_dir.mkdir(exist_ok=True);data=data_dir/"_test_preflight_input.csv";data.write_text(csv_text,encoding="utf-8")
    try:
        spec=_spec("run_"+"7"*32,recipe="etc.processing_csv",task_subtype="Processing",data_path=data.relative_to(PROJECT).as_posix())
        bundle,digest=create_bundle(tmp_path/"artifacts","run_"+"7"*32,spec,project_root=PROJECT)
        with pytest.raises((RuntimeError,ValueError),match="Preflight|preflight|Pinned|column|input"):
            execute_bundle(bundle,digest)
        assert not (bundle/"output"/"result.json").exists()
    finally:data.unlink(missing_ok=True)

def test_processing_result_marks_real_input_not_synthetic(tmp_path):
    data_dir=PROJECT/"agent_platform"/"data";data_dir.mkdir(exist_ok=True);data=data_dir/"_test_real_input.csv";data.write_text("value\n1\n2\n3\n",encoding="utf-8")
    try:
        spec=_spec("run_"+"8"*32,recipe="etc.processing_csv",task_subtype="Processing",data_path=data.relative_to(PROJECT).as_posix())
        bundle,digest=create_bundle(tmp_path/"artifacts","run_"+"8"*32,spec,project_root=PROJECT)
        result=execute_bundle(bundle,digest)
        report=json.loads((bundle/"output"/"report.json").read_text(encoding="utf-8"))
        assert report["result"]["summary"]["synthetic"] is False and report["result"]["summary"]["rows"]==3
    finally:data.unlink(missing_ok=True)

@pytest.mark.parametrize("subtype,required",[("EDA",{"summary","report"}),("Processing",{"dataset","summary","report"}),("Testing",{"test-results","report"}),("Other",{"task-output","report"})])
def test_etc_subtypes_emit_distinct_pinned_output_contracts(tmp_path,subtype,required):
    from agent_platform.execution import runner
    from agent_platform.ports.research_outputs import EDITABLE_WORKLOAD_RUNNER_REFERENCE

    run_id="run_"+hashlib.sha256(subtype.encode()).hexdigest()[:32]
    spec=_spec(run_id,recipe="etc.processing_csv",task_subtype=subtype)
    bundle,digest=create_bundle(tmp_path/"artifacts",run_id,spec,project_root=PROJECT)
    manifest=load_verified(bundle,digest)
    context=runner._context(bundle,manifest,(bundle/"output").resolve())
    assert list(context)==EDITABLE_WORKLOAD_RUNNER_REFERENCE["context_fields"]
    assert context["output_dir"]==(bundle/"output").resolve()
    assert list(context["environment"])==EDITABLE_WORKLOAD_RUNNER_REFERENCE["environment_fields"]
    result=execute_bundle(bundle,digest)
    assert result["result_schema"]["task_subtype"]==subtype
    assert required.issubset({item["kind"] for item in result["artifacts"]})
    assert not result["measurements"] and result["payload"]
    if subtype=="Processing":
        assert result["payload"]=={"rows":100,"synthetic":True}
        outputs={item["path"]:item["kind"] for item in result["artifacts"]}
        assert {"output/processed.csv":"dataset","output/summary.json":"summary",
                "output/report.json":"report"}.items()<=outputs.items()
        assert not (bundle/"output"/"output").exists()
        assert json.loads((bundle/"output"/"preflight.json").read_text(encoding="utf-8"))["measurements"]["passed"] is True
        checked=validate_result(bundle/"output"/"result.json",digest)
        assert checked["payload"]==result["payload"] and checked["measurements"]=={}

def test_killed_training_attempt_resumes_to_uninterrupted_result(tmp_path):
    source=PROJECT/"agent_platform"/"workloads"/"training_linear.py"
    first_spec=_spec("run_"+"9"*32,source_path=source.relative_to(PROJECT).as_posix(),source_sha256=hashlib.sha256(source.read_bytes()).hexdigest());first_spec["run_id"]="run_"+"9"*32
    first_spec["config"]={"seed":31,"steps":80,"step_delay_seconds":0.01}
    interrupted,digest=create_bundle(tmp_path/"artifacts",first_spec["run_id"],first_spec,project_root=PROJECT)
    env=os.environ.copy();env.update({"PYTHONPATH":str(interrupted/"harness"),"AILAB_BUNDLE_PATH":str(interrupted),"AILAB_EXPECTED_MANIFEST_SHA256":digest,"AILAB_EXECUTION_ID":"kill-test"})
    process=subprocess.Popen([sys.executable,"-I",str(interrupted/"run_bundle.py")],cwd=interrupted,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    checkpoint=interrupted/"output"/"checkpoint.json";deadline=time.monotonic()+15
    while time.monotonic()<deadline and not checkpoint.exists() and process.poll() is None:time.sleep(.02)
    assert checkpoint.is_file() and process.poll() is None
    process.terminate();process.wait(timeout=10)
    checkpoint_record=json.loads(checkpoint.read_text(encoding="utf-8"));state=checkpoint_record["state"]
    state_bytes=json.dumps(state,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
    assert hashlib.sha256(state_bytes).hexdigest()==checkpoint_record["sha256"]
    resumed_spec={**first_spec,"run_id":"run_"+"a"*32,"resume_state":state,"parent_run_id":first_spec["run_id"]}
    resumed,resume_hash=create_bundle(tmp_path/"artifacts",resumed_spec["run_id"],resumed_spec,project_root=PROJECT)
    resumed_result=execute_bundle(resumed,resume_hash)
    complete_spec={**first_spec,"run_id":"run_"+"b"*32,"config":{**first_spec["config"],"step_delay_seconds":0}}
    complete,complete_hash=create_bundle(tmp_path/"artifacts",complete_spec["run_id"],complete_spec,project_root=PROJECT)
    complete_result=execute_bundle(complete,complete_hash)
    assert resumed_result["measurements"]==complete_result["measurements"]
    resumed_checkpoint=json.loads((resumed/"output"/"checkpoint.json").read_text(encoding="utf-8"))["state"]
    complete_checkpoint=json.loads((complete/"output"/"checkpoint.json").read_text(encoding="utf-8"))["state"]
    assert resumed_checkpoint["model"]==complete_checkpoint["model"] and resumed_checkpoint["optimizer"]==complete_checkpoint["optimizer"]
    tampered=bytearray((resumed/"input"/"resume-state.json").read_bytes());tampered[-2]^=1;(resumed/"input"/"resume-state.json").write_bytes(tampered)
    with pytest.raises(ValueError,match="Resume checkpoint"):
        execute_bundle(resumed,resume_hash)

def test_cli_json_errors_and_literal_double_dash(capsys,monkeypatch):
    from agent_platform.apps.cli import __main__ as cli
    main=cli.main
    monkeypatch.setattr(cli,"read_config",lambda project:{})
    code=main(["--json","run","start"])
    parsed=json.loads(capsys.readouterr().out)
    assert code==2 and parsed["exit_code"]==2 and "required" in parsed["error"]
    code=main(["ask","--","--json"])
    output=capsys.readouterr()
    assert code==2 and output.out=="" and "Select a workspace" in output.err

def test_cli_json_normalization_config_and_project_errors(tmp_path,capsys):
    from agent_platform.apps.cli.__main__ import main
    code=main(["--json","--api","status"])
    output=capsys.readouterr();assert code==2 and json.loads(output.out)["exit_code"]==2 and not output.err
    code=main(["--json","--api"])
    output=capsys.readouterr();assert code==2 and json.loads(output.out)["exit_code"]==2 and not output.err
    code=main(["--json","--project",str(tmp_path),"status"])
    output=capsys.readouterr();assert code==2 and json.loads(output.out)["exit_code"]==2 and not output.err
    project=tmp_path/"project";project.mkdir();(project/"agent_platform").mkdir();(project/".runtime").mkdir();(project/".runtime"/"ailab.json").write_text('["invalid shape"]',encoding="utf-8")
    code=main(["--json","--project",str(project),"status"])
    output=capsys.readouterr();assert code==2 and json.loads(output.out)["exit_code"]==2 and not output.err

def test_cli_omitted_launch_options_preserve_saved_experiment_defaults(tmp_path,monkeypatch,capsys):
    import agent_platform.apps.cli.__main__ as cli_module
    project=tmp_path/"project";project.mkdir();(project/"agent_platform").mkdir();(project/".runtime").mkdir()
    (project/".runtime"/"ailab.json").write_text(json.dumps({"api_url":"http://127.0.0.1:1","workspace_id":"ws_saved"}),encoding="utf-8")
    calls=[]
    class FakeClient:
        def __init__(self,*args,**kwargs):pass
        def scope(self,workspace):return f"/v1/workspaces/{workspace}"
        def call(self,method,path,payload=None,headers=None):calls.append((method,path,payload,headers));return {"id":"run_saved"}
    monkeypatch.setattr(cli_module,"ApiClient",FakeClient)
    code=cli_module.main(["--json","--project",str(project),"run","start","exp_saved"])
    capsys.readouterr()
    assert code==0 and calls[0][2]=={"provider":"local"}
    assert cli_module.main(["--json","--project",str(project),"requests","list","--limit","7"])==0
    capsys.readouterr()
    assert cli_module.main(["--json","--project",str(project),"request","show","req/with space"])==0
    capsys.readouterr()
    assert calls[-2][0:2]==("GET","/v1/workspaces/ws_saved/requests?limit=7")
    assert calls[-1][0:2]==("GET","/v1/workspaces/ws_saved/requests/req%2Fwith%20space")

def test_cli_reports_rejected_non_executable_run_as_structured_api_error(tmp_path,monkeypatch,capsys):
    import agent_platform.apps.cli.__main__ as cli_module
    from agent_platform.sdk.client import ApiError
    project=tmp_path/"project";project.mkdir();(project/"agent_platform").mkdir();(project/".runtime").mkdir()
    (project/".runtime"/"ailab.json").write_text(json.dumps({"api_url":"http://127.0.0.1:8780","workspace_id":"ws_saved"}),encoding="utf-8")
    class RejectedClient:
        def __init__(self,*args,**kwargs):pass
        @staticmethod
        def scope(workspace):return "/v1/workspaces/"+workspace
        def call(self,*args,**kwargs):raise ApiError(422,'{"detail":"This experiment has no executable local recipe"}')
    monkeypatch.setattr(cli_module,"ApiClient",RejectedClient)
    code=cli_module.main(["--json","--project",str(project),"run","start","exp_without_recipe"])
    output=capsys.readouterr();parsed=json.loads(output.out)
    assert code==4 and parsed["status"]==422 and "no executable local recipe" in parsed["error"] and output.err==""

def test_local_success_waits_for_exact_child_process_tree_exit(tmp_path):
    source=PROJECT/"agent_platform"/"workloads"/"_test_process_tree.py"
    source.write_text("import os,subprocess,sys,json\nfrom pathlib import Path\ndef preflight(context): return {'passed': True, 'scope': 'process tree'}\ndef run(context):\n out=Path(context['output_dir']);out.mkdir(parents=True,exist_ok=True)\n child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'])\n (out/'child.pid').write_text(str(child.pid))\n (out/'report.txt').write_text('complete');(out/'task-output.json').write_text(json.dumps({'description':'process tree'}))\n return {'measurements':{},'payload':{'description':'process tree'},'artifacts':[{'kind':'task-output','path':'task-output.json'},{'kind':'report','path':'report.txt'}]}\n",encoding="utf-8")
    try:
        spec=_spec("run_"+"c"*32,recipe="etc.processing_csv",task_subtype="Other",source_path=source.relative_to(PROJECT).as_posix(),source_sha256=hashlib.sha256(source.read_bytes()).hexdigest())
        bundle,digest=create_bundle(tmp_path/"artifacts","run_"+"c"*32,spec,project_root=PROJECT)
        env=LocalNotebookEnv(PROJECT,tmp_path/"artifacts",timeout_seconds=20);handle=env.prepare(str(bundle),"run_"+"c"*32,digest);env.submit(handle)
        completion=bundle/"output"/"completion.json";deadline=time.monotonic()+15
        while time.monotonic()<deadline and not completion.is_file():time.sleep(.03)
        assert completion.is_file() and (bundle/"output"/"child.pid").is_file()
        observed=env.inspect(handle)
        assert observed.state=="RUNNING",observed
        receipt=env.request_cancel(handle)
        assert receipt.acknowledged and receipt.terminal_confirmed,receipt
        assert env.inspect(handle).state=="SUCCEEDED"
    finally:source.unlink(missing_ok=True)

@pytest.mark.skipif(os.name=="nt",reason="POSIX attempt process-group containment is verified by this Linux test; Windows uses Job Object coverage")
def test_posix_cancel_contains_runner_and_redirected_descendant(tmp_path):
    source=PROJECT/"agent_platform"/"workloads"/"_test_posix_tree.py"
    source.write_text("import subprocess,sys,time\nfrom pathlib import Path\ndef preflight(context):return {'passed':True,'scope':'POSIX tree'}\ndef run(context):\n out=Path(context['output_dir']);out.mkdir(parents=True,exist_ok=True)\n child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n (out/'child.pid').write_text(str(child.pid))\n time.sleep(30)\n return {'measurements':{},'artifacts':[]}\n",encoding="utf-8")
    try:
        run_id="run_"+"e"*32;spec=_spec(run_id,recipe="etc.processing_csv",task_subtype="Processing",source_path=source.relative_to(PROJECT).as_posix(),source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),preflight=False)
        bundle,digest=create_bundle(tmp_path/"artifacts",run_id,spec,project_root=PROJECT)
        env=LocalNotebookEnv(PROJECT,tmp_path/"artifacts",timeout_seconds=30);handle=env.prepare(str(bundle),run_id,digest);receipt=env.submit(handle)
        child_pid=bundle/"output"/"child.pid";deadline=time.monotonic()+15
        while time.monotonic()<deadline and not child_pid.is_file():time.sleep(.03)
        assert child_pid.is_file(),"workload descendant did not start"
        pid=int(child_pid.read_text());observed=env.inspect(receipt.handle)
        assert observed.state=="RUNNING",observed
        cancelled=env.request_cancel(receipt.handle)
        assert cancelled.acknowledged and cancelled.terminal_confirmed,cancelled
        deadline=time.monotonic()+5
        while time.monotonic()<deadline and Path(f"/proc/{pid}").exists():time.sleep(.05)
        assert not Path(f"/proc/{pid}").exists(),"cancel acknowledgement arrived while workload descendant remained alive"
    finally:source.unlink(missing_ok=True)

def test_scoped_cli_real_api_run_survives_owned_server_restart(tmp_path):
    import signal,socket,httpx
    with socket.socket() as sock:sock.bind(("127.0.0.1",0));port=sock.getsockname()[1]
    origin=f"http://127.0.0.1:{port}"
    env={key:os.environ[key] for key in ("PATH","SystemRoot","WINDIR","TEMP","TMP","SystemDrive") if key in os.environ}
    env.update({"PYTHONPATH":str(PROJECT),"AGENT_CATALOG_PATH":str(tmp_path/"catalog.sqlite3"),"AGENT_AUTH_MODE":"local","AGENT_LOCAL_USER":"m2-local","AGENT_PUBLIC_URL":origin})
    def start():
        options={"creationflags":subprocess.CREATE_NEW_PROCESS_GROUP} if os.name=="nt" else {}
        process=subprocess.Popen([sys.executable,"-m","uvicorn","agent_platform.apps.api.main:app","--host","127.0.0.1","--port",str(port),"--no-access-log"],cwd=PROJECT,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,**options)
        deadline=time.monotonic()+20
        while time.monotonic()<deadline:
            if process.poll() is not None:raise RuntimeError("Owned API process exited during startup")
            try:
                if httpx.get(origin+"/health",timeout=.5).status_code==200:return process
            except httpx.HTTPError:time.sleep(.05)
        process.kill();process.wait(timeout=5);raise TimeoutError("Owned API did not become healthy")
    def stop(process):
        if process.poll() is None:
            process.send_signal(signal.CTRL_BREAK_EVENT if os.name=="nt" else signal.SIGTERM)
            try:process.wait(timeout=8)
            except subprocess.TimeoutExpired:process.kill();process.wait(timeout=5)
        if os.name=="nt":assert process.returncode in {0,3}
        else:assert process.returncode in {0,-signal.SIGTERM}
    def cli(*args):
        result=subprocess.run([sys.executable,"-m","agent_platform.apps.cli","--project",str(PROJECT),"--api",origin,"--json",*args],cwd=tmp_path,env=env,capture_output=True,text=True,timeout=15)
        assert result.returncode==0,result.stderr+result.stdout
        return json.loads(result.stdout)
    process=start()
    try:
        ws=cli("workspace","create","Restart integration","restart-integration")
        workspace=ws["id"]
        cli("--workspace",workspace,"ask","resume this local run")
        with httpx.Client(base_url=origin,timeout=5) as client:
            prefix=f"/v1/workspaces/{workspace}"
            exp=client.post(prefix+"/experiments",json={"name":"Restart CPU","objective":"prove local process continuity","code_ref":"local","config":{"recipe":"training.linear_synthetic","run_config":{"step_delay_seconds":0.03}}}).json()
        created=cli("--workspace",workspace,"run","start",exp["id"],"--steps","200","--idempotency-key","m2-restart-acceptance")
        run_id=created["id"]
        cli("--workspace",workspace,"run","note",run_id,"persisted note")
        cli("--workspace",workspace,"run","comment",run_id,"persisted comment")
        deadline=time.monotonic()+20;record=None
        while time.monotonic()<deadline:
            with httpx.Client(base_url=origin,timeout=5) as client:record=client.get(prefix+f"/runs/{run_id}").json()
            if record["status"]=="RUNNING":break
            time.sleep(.05)
        assert record and record["status"]=="RUNNING",record
        stop(process);process=start()
        deadline=time.monotonic()+30;record=None
        while time.monotonic()<deadline:
            with httpx.Client(base_url=origin,timeout=5) as client:record=client.get(prefix+f"/runs/{run_id}").json()
            if record["status"] in {"SUCCEEDED","FAILED"}:break
            time.sleep(.1)
        assert record and record["status"]=="SUCCEEDED",record
        assert record["primary_metric_name"]=="mse" and record["metrics"]["mse"]>=0 and "persisted note" in record["notes"]
        comparison=cli("--workspace",workspace,"run","diff",run_id,run_id)
        assert comparison["comparison"]["comparable"] and comparison["files"]==[]
        with httpx.Client(base_url=origin,timeout=5) as client:
            assert client.get(prefix+f"/runs/{run_id}/comments").json()[0]["body"]=="persisted comment"
            assert {item["kind"] for item in client.get(prefix+f"/runs/{run_id}/artifacts").json()} >= {"notebook","source","report","checkpoint"}
            assert client.get("/").status_code==200
    finally:
        stop(process)


def test_acked_kaggle_restart_resumes_exact_monitor_without_resubmitting(tmp_path,monkeypatch):
    import json
    from datetime import datetime,timezone
    from agent_platform.apps import bootstrap
    from agent_platform.ports.notebook_env import LaunchReceipt,LogDelta,MonitorPolicy,RunObservation
    state={"submits":0,"inspects":0}
    class FakeKaggle:
        def __init__(self,*args,**kwargs):pass
        def prepare(self,bundle_ref,run_id,manifest_sha256,context=None):
            return json.dumps({"adapter":"kaggle-v1","attempt_id":"fixture","run_id":run_id,
                               "bundle_ref":bundle_ref,"manifest_sha256":manifest_sha256},sort_keys=True)
        def submit(self,handle,*,before_submit=None):
            if before_submit:before_submit()
            state["submits"]+=1
            return LaunchReceipt(json.loads(handle)["run_id"],handle,datetime.now(timezone.utc))
        def monitor_policy(self,handle):return MonitorPolicy(detached=True,initial_poll_seconds=.02,maximum_poll_seconds=.05)
        def inspect(self,handle):
            state["inspects"]+=1
            return RunObservation("RUNNING",datetime.now(timezone.utc))
        def pull_logs(self,handle,cursor,limit,*,final=False):
            raise TimeoutError("Fixture output endpoint is unavailable")
        def request_cancel(self,handle):return CancellationReceipt(False,False,not_sent=True)
        def collect(self,handle):raise AssertionError("A RUNNING fixture must not collect outputs")
        def collect_checkpoint(self,handle):return None
    monkeypatch.setattr(bootstrap,"KaggleNotebookEnv",FakeKaggle)
    settings=Settings(catalog_path=tmp_path/"catalog.sqlite3")
    first=Platform(settings);second=None
    try:
        first.initialize();ws=first.workspaces.create(name="Kaggle restart",slug="kaggle-restart",actor_id=settings.local_user)
        rt=first.workspace(ws.id)
        exp=rt.experiments.create(workspace_id=ws.id,name="Pinned remote attempt",objective="verify restart",actor_id=settings.local_user)
        rt.experiments.attach_code(exp.id,code_ref="fixture:remote",notebook_path=None,actor_id=settings.local_user)
        run_id="run_"+"e"*32
        spec=_spec(run_id,workspace_id=ws.id,experiment_id=exp.id,account_username="alice",target_runtime={"provider":"kaggle","python":"3.12"})
        run=rt.runs.launch(exp.id,provider="kaggle",account_ref="alice.txt",actor_id=settings.local_user,
                           request_key="acked-remote-restart",execution_spec=spec)
        deadline=time.monotonic()+15;saved=None
        while time.monotonic()<deadline:
            saved=rt.workbench.execution(run.id)
            if saved and saved.state=="RUNNING":break
            time.sleep(.05)
        assert saved and saved.state=="RUNNING" and state["submits"]==1
        # Exact status remains observable while the saved app state is
        # deliberately uncertain; only monitor adoption may restore it.
        rt.runs.mark_submission_uncertain(run.id,reason="restart fixture uncertainty")
        first.close()
        second=Platform(settings);second.initialize();rt2=second.workspace(ws.id)
        deadline=time.monotonic()+8
        while time.monotonic()<deadline and rt2.runs.require(run.id).status!=RunStatus.RUNNING:time.sleep(.03)
        assert rt2.runs.require(run.id).status==RunStatus.RUNNING
        assert state["submits"]==1 and state["inspects"]>=2
        assert rt2.workbench.execution(run.id).state=="RUNNING"
    finally:
        if second is not None:second.close()
        else:first.close()


def test_ambiguous_save_cancel_intent_survives_restart_and_exact_running_recovery(tmp_path,monkeypatch):
    from threading import Event,Thread
    from datetime import datetime,timezone
    from agent_platform.apps import bootstrap
    from agent_platform.ports.notebook_env import LaunchReceipt,LogDelta,MonitorPolicy,RunObservation
    state={"submits":0,"cancels":0,"block_save":Event(),"allow_response":Event()}
    class FakeKaggle:
        def __init__(self,*args,**kwargs):pass
        def prepare(self,bundle_ref,run_id,manifest_sha256,context=None):
            return json.dumps({"adapter":"kaggle-v1","attempt_id":"fixture-"+run_id,
                "run_id":run_id,"account_ref":"alice.txt","username":"alice","slug":"alice/ailab-"+run_id[-32:],
                "bundle_ref":bundle_ref,"manifest_sha256":manifest_sha256,"version":None})
        def submit(self,handle,*,before_submit=None):
            if before_submit:before_submit()
            state["submits"]+=1;state["block_save"].set()
            assert state["allow_response"].wait(5)
            raise TimeoutError("SAVE response lost after request transmission")
        def monitor_policy(self,handle):return MonitorPolicy(detached=True,initial_poll_seconds=.02,maximum_poll_seconds=.05)
        def inspect(self,handle):return RunObservation("RUNNING",datetime.now(timezone.utc))
        def pull_logs(self,handle,cursor,limit,*,final=False):return LogDelta("fixture:v1",str(cursor),(),False,datetime.now(timezone.utc))
        def request_cancel(self,handle):
            state["cancels"]+=1
            return CancellationReceipt(False,False,not_sent=True)
        def collect(self,handle):raise AssertionError("running fixture cannot collect")
        def collect_checkpoint(self,handle):return None
    monkeypatch.setattr(bootstrap,"KaggleNotebookEnv",FakeKaggle)
    settings=Settings(catalog_path=tmp_path/"catalog.sqlite3")
    first=Platform(settings);second=None;worker=None
    try:
        first.initialize();first.scheduler.stop()
        first.notebook_env=FakeKaggle()
        ws=first.workspaces.create(name="Ambiguous cancel",slug="ambiguous-cancel",actor_id=settings.local_user)
        runtime=first.workspace(ws.id)
        exp=runtime.experiments.create(workspace_id=ws.id,name="Pinned remote",objective="preserve cancel after lost response",actor_id=settings.local_user)
        runtime.experiments.attach_code(exp.id,code_ref="fixture:remote",notebook_path=None,actor_id=settings.local_user)
        run_id="run_"+"c"*32;spec=_spec(run_id,workspace_id=ws.id,experiment_id=exp.id,account_username="alice",target_runtime={"provider":"kaggle","python":"3.12"})
        run=Run(workspace_id=ws.id,experiment_id=exp.id,provider="kaggle",account_ref="alice.txt",requested_by=settings.local_user,spec_snapshot={"execution_spec":spec})
        run.transition(RunStatus.QUEUED);runtime.run_repository.save(run)
        runtime.jobs.enqueue("run.submit",{"run_id":run.id,"execution_spec":spec})
        submit_job=runtime.jobs.dequeue(kind="run.submit",require_execution=True);assert submit_job
        worker=Thread(target=runtime.execution.execute_submission,args=(submit_job,),daemon=True);worker.start()
        assert state["block_save"].wait(10)
        runtime.runs.request_cancel(run.id,actor_id=settings.local_user)
        state["allow_response"].set();worker.join(10);assert not worker.is_alive()
        assert runtime.runs.require(run.id).status==RunStatus.SUBMISSION_UNCERTAIN
        assert runtime.workbench.cancel_operation_state(run.id)=="NOT_SENT"
        cancel_job=runtime.jobs.dequeue(kind="run.cancel");assert cancel_job
        runtime.execution.process_cancel(cancel_job)
        assert runtime.workbench.cancel_operation_state(run.id)=="NOT_SENT"
        saved=runtime.workbench.execution(run.id);assert saved and saved.handle
        first.close()
        second=Platform(settings);second.initialize();runtime2=second.workspace(ws.id)
        deadline=time.monotonic()+8
        while time.monotonic()<deadline and runtime2.runs.require(run.id).status!=RunStatus.CANCEL_REQUESTED:
            time.sleep(.03)
        assert runtime2.runs.require(run.id).status==RunStatus.CANCEL_REQUESTED
        assert state["submits"]==1
        assert runtime2.workbench.cancel_operation_state(run.id) in {"NOT_SENT","INTENT","RETRY_READY"}
    finally:
        state["allow_response"].set()
        if worker is not None:worker.join(5)
        if second is not None:second.close()
        else:first.close()


@pytest.mark.parametrize("provider_state",["ACKNOWLEDGED","UNCONFIRMED"])
def test_cancel_intent_marker_never_overwrites_a_sent_or_ambiguous_operation(platform,provider_state):
    platform.scheduler.stop()
    ws=platform.workspaces.create(name=f"Cancel marker {provider_state}",slug=f"cancel-marker-{provider_state.lower()}",actor_id=platform.settings.local_user)
    runtime=platform.workspace(ws.id)
    exp=runtime.experiments.create(workspace_id=ws.id,name="Cancellation identity",objective="preserve provider operation state",actor_id=platform.settings.local_user)
    runtime.experiments.attach_code(exp.id,code_ref="fixture:remote",notebook_path=None,actor_id=platform.settings.local_user)
    run=Run(workspace_id=ws.id,experiment_id=exp.id,provider="kaggle",requested_by=platform.settings.local_user)
    run.transition(RunStatus.QUEUED);runtime.run_repository.save(run)
    state,created=runtime.workbench.begin_cancel_operation(run.id);assert created and state=="INTENT"
    assert runtime.workbench.finish_cancel_operation(run.id,provider_state,"existing provider operation")
    assert not runtime.workbench.ensure_cancel_not_sent(run.id,"preserve user intent")
    assert runtime.workbench.cancel_operation_state(run.id)==provider_state


def test_remote_monitor_pool_deduplicates_per_run_and_observes_more_handles_than_slots():
    from threading import Event,Lock
    from types import SimpleNamespace
    from agent_platform.ports.notebook_env import MonitorPolicy
    platform=object.__new__(Platform)
    platform._stopping=False
    platform._remote_monitor_workers={};platform._remote_monitor_queue={};platform._remote_monitor_after={}
    platform._remote_monitor_lock=Lock()
    platform.notebook_env=SimpleNamespace(monitor_policy=lambda handle:MonitorPolicy(True,3,30))
    counts={};active=0;peak=0;gate=Event();lock=Lock()
    class Execution:
        def monitor(self,run_id,*args):
            nonlocal active,peak
            with lock:
                counts[run_id]=counts.get(run_id,0)+1;active+=1;peak=max(peak,active)
            if run_id.endswith("1"):gate.wait(2)
            else:time.sleep(.03)
            with lock:active-=1
    class Runs:
        def require(self,run_id):return SimpleNamespace(status=RunStatus.RUNNING)
    runtime=SimpleNamespace(execution=Execution(),runs=Runs())
    try:
        args=(runtime,"run_1","opaque-1",None,"d","bundle")
        platform._queue_remote_monitor(*args,force=True)
        deadline=time.monotonic()+2
        while time.monotonic()<deadline:
            with platform._remote_monitor_lock:
                if "run_1" in platform._remote_monitor_workers:break
            time.sleep(.005)
        platform._queue_remote_monitor(*args,force=True)
        for suffix in ("2","3"):
            platform._queue_remote_monitor(runtime,"run_"+suffix,"opaque-"+suffix,None,"d","bundle",force=True)
        time.sleep(.1)
        gate.set()
        deadline=time.monotonic()+3
        while time.monotonic()<deadline:
            with platform._remote_monitor_lock:
                if not platform._remote_monitor_workers and not platform._remote_monitor_queue:break
            time.sleep(.01)
        assert counts=={"run_1":1,"run_2":1,"run_3":1}
        assert peak<=2
        with platform._remote_monitor_lock:
            platform._stopping=True
            platform._remote_monitor_queue["run_4"]=(runtime,"opaque-4",None,"d","bundle")
            platform._fill_remote_monitor_slots_locked()
        assert counts.get("run_4",0)==0
    finally:
        gate.set()
        with platform._remote_monitor_lock:workers=list(platform._remote_monitor_workers.values())
        for worker in workers:worker.join(timeout=2)
