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
        run.transition(RunStatus.QUEUED);runtime.run_repository.save(run)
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
        assert client.get(base+f"/runs/{run_id}/comments").json()[0]["body"]=="workspace discussion"
        stored=platform.workspace(ws["id"]).workbench.list_requests()
        assert stored[0]["id"]==ask.json()["id"] and stored[0]["stages"][-1]["state"]=="WAITING_USER"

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

@pytest.mark.parametrize("expiry_stage",["preparation","environment_install","bundle_recording","before_launch"])
def test_expired_submit_claim_never_crosses_local_launch_boundary(platform,expiry_stage):
    platform.scheduler.stop()
    ws=platform.workspaces.create(name=f"Lease {expiry_stage}",slug=f"lease-{expiry_stage}",actor_id=platform.settings.local_user)
    runtime=platform.workspace(ws.id)
    exp=runtime.experiments.create(workspace_id=ws.id,name="Pinned CPU sample",objective="verify expiry fencing",actor_id=platform.settings.local_user)
    runtime.experiments.attach_code(exp.id,code_ref="local:training.linear_synthetic",notebook_path=None,actor_id=platform.settings.local_user)
    run_id="run_"+hashlib.sha256(exp.id.encode()).hexdigest()[:32]
    spec=_spec(run_id,workspace_id=ws.id,experiment_id=exp.id)
    run=Run(workspace_id=ws.id,experiment_id=exp.id,provider="local",requested_by=platform.settings.local_user,spec_snapshot={"execution_spec":spec})
    run.transition(RunStatus.QUEUED);runtime.run_repository.save(run)
    runtime.jobs.lease_seconds=.04 if expiry_stage in {"preparation","environment_install"} else .5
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
        def slow_starting_event(event):
            value=original_publish(event)
            if event.event_type=="run.starting":time.sleep(.65)
            return value
        runtime.events.publish=slow_starting_event
    submitted=[]
    runtime.execution.notebook_env.submit=lambda handle: submitted.append(handle)
    runtime.execution.execute_submission(claimed)
    assert not submitted
    current=runtime.runs.require(run.id)
    if expiry_stage in {"preparation","environment_install","bundle_recording"}:
        assert current.status==RunStatus.QUEUED
    else:
        assert current.status==RunStatus.STARTING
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
    class Jobs:
        def renew(self,job):pass
        def ack(self,job):pass
    class Runs:
        def get(self,run_id):return type("Run",(),{"status":RunStatus.CANCEL_REQUESTED})()
    class Evidence:
        messages=[]
        def execution(self,run_id):return type("Execution",(),{"handle":"opaque-handle"})()
        def append_log(self,run_id,message):self.messages.append(message)
    class Adapter:
        def request_cancel(self,handle):return CancellationReceipt(False,False)
    service=object.__new__(RunExecutionService);service.jobs=Jobs();service.runs=Runs();service.evidence=Evidence();service.notebook_env=Adapter()
    service.process_cancel(type("Job",(),{"payload":{"run_id":"run_test"}})())
    assert service.evidence.messages==["Local adapter did not confirm the cancellation request; run remains CANCEL_REQUESTED while status is reconciled."]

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
    run_id="run_"+hashlib.sha256(subtype.encode()).hexdigest()[:32]
    spec=_spec(run_id,recipe="etc.processing_csv",task_subtype=subtype,preflight=False)
    bundle,digest=create_bundle(tmp_path/"artifacts",run_id,spec,project_root=PROJECT)
    result=execute_bundle(bundle,digest)
    assert result["result_schema"]["task_subtype"]==subtype
    assert required.issubset({item["kind"] for item in result["artifacts"]})
    assert not result["measurements"] and result["payload"]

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

def test_cli_json_errors_and_literal_double_dash(capsys):
    from agent_platform.apps.cli.__main__ import main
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
