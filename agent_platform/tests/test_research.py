from __future__ import annotations

import json
import hashlib
import base64
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread

from fastapi.testclient import TestClient

from agent_platform.apps.api.main import create_app
from agent_platform.ports.agent_runtime import RuntimeCancelled, RuntimePermissionRequired, RuntimeProgress, RuntimeResult
from agent_platform.ports.agent_runtime import RuntimeRequest, RuntimeUncertain
from agent_platform.ports.errors import ConflictError
from agent_platform.infrastructure.agent_runtime import AcpAgentRuntime, ApiAgentRuntime, CodexCliRuntime, HeadlessCliRuntime, parse_codex_jsonl


def test_request_pins_context_and_persists_explicit_g2_wait(platform):
    with TestClient(create_app(platform=platform),base_url="http://127.0.0.1",client=("127.0.0.1",50132)) as client:
        ws=client.post("/v1/workspaces",json={"name":"Research","slug":"research-g2"}).json()
        base=f"/v1/workspaces/{ws['id']}"
        client.put(base+"/config",json={"baseline":{"experiment_id":"exp-base"},"data":{"version":"v7","sha256":"ab"*32},"evaluation":{"metric":"auc","direction":"maximize","scope":"fold-1"}})
        disabled_profile=client.post(base+"/requests",json={"text":"Use the configured local profile","task_kind":"TRAINING",
            "agent_profile":"codex-local","runtime_kind":"cli","budget":{"max_minutes":5,"max_repair_attempts":0},
            "autonomy":"propose_only"},headers={"Idempotency-Key":"disabled-profile"})
        assert disabled_profile.status_code==202 and disabled_profile.json()["status"]=="WAITING_USER"
        assert "installed_cli_or_runtime_authorization" in disabled_profile.json()["missing_items"]
        assert "REASONING_EFFORT=max" in disabled_profile.json()["required_action"]
        headers={"Idempotency-Key":"api-request-once"}
        response=client.post(base+"/requests",json={"text":"Try a bounded feature change","task_kind":"TRAINING"},headers=headers)
        assert response.status_code==202,response.text
        request=response.json()
        assert request["status"]=="WAITING_USER"
        assert {"agent_profile","runtime_kind","budget_and_autonomy","installed_cli_or_runtime_authorization"}.issubset(request["missing_items"])
        assert request["baseline_id"]=="exp-base" and request["data_spec"]["version"]=="v7"
        assert request["evaluation"]["metric"]=="auc" and request["comparability"]=="UNVERIFIED"
        assert request["context_sha256"] and all(stage["state"] in {"SUCCEEDED","WAITING_USER"} for stage in request["stages"])
        assert "secret" not in json.dumps(request).lower()
        partial_budget=client.post(base+"/requests",json={"text":"Partial budget","task_kind":"TRAINING",
            "agent_profile":"codex-local","runtime_kind":"cli","budget":{"max_repair_attempts":0},
            "autonomy":"propose_only"})
        assert partial_budget.status_code==400
        assert partial_budget.json()["error"]=="Budget must specify max_minutes from 1 to 120"
        duplicate=client.post(base+"/requests",json={"text":"Try a bounded feature change","task_kind":"TRAINING"},headers=headers)
        assert duplicate.status_code==202 and duplicate.json()["id"]==request["id"]
        collision=client.post(base+"/requests",json={"text":"Changed intent","task_kind":"TRAINING"},headers=headers)
        assert collision.status_code==409 and "different research request" in collision.text
        profile_collision=client.post(base+"/requests",json={"text":"Try a bounded feature change","task_kind":"TRAINING","agent_profile":"codex-local"},headers=headers)
        assert profile_collision.status_code==409
        pin_collision=client.post(base+"/requests",json={"text":"Try a bounded feature change","task_kind":"TRAINING","baseline_id":"different-baseline"},headers=headers)
        assert pin_collision.status_code==409
        forged=client.post(base+"/requests",json={"text":"Do work","agent_profile":"codex-local","runtime_kind":"cli","executable":"C:/evil.exe"})
        assert forged.status_code==422
        rejected=client.post(base+"/requests",json={"text":"use api_key=fixture_secret_value_12345","task_kind":"TRAINING"})
        assert rejected.status_code==400 and "fixture_secret_value_12345" not in rejected.text
        query_secret=client.post(base+"/requests",json={"text":"Inspect https://example.test/data?token=fixture_secret_value_12345","task_kind":"TRAINING"})
        assert query_secret.status_code==400 and "fixture_secret_value_12345" not in query_secret.text
        endpoint_secret=client.post(base+"/requests",json={"text":"Do work","runtime_kind":"api",
            "endpoint":"https://agent.example/run?token=fixture_secret_value_12345","credential_env":"AGENT_KEY"})
        assert endpoint_secret.status_code==400 and "fixture_secret_value_12345" not in endpoint_secret.text
        pin_secret=client.post(base+"/requests",json={"text":"Process data","task_kind":"Processing",
            "data_spec":{"dataset_id":"fixture","sha256":"ff"*32,"source_url":"https://example.test/data?token=fixture_secret_value_12345","expected_outputs":["out.csv"]}})
        assert pin_secret.status_code==400 and "fixture_secret_value_12345" not in pin_secret.text
        # Restart-style read through a newly composed workspace store remains SQLite-only/durable.
        assert platform.workspace(ws["id"]).workbench.get_request(ws["id"],request["id"])["id"]==request["id"]


VALID_ETC_WORKLOAD = b'''from pathlib import Path

def preflight(context):
    return {"passed": True, "scope": {"rows": 3, "device": "cpu"}}

def run(context):
    output = Path(context["output_dir"])
    output.mkdir(parents=True, exist_ok=True)
    (output / "processed.csv").write_text("value,normalized\\n1,0.333333\\n2,0.666667\\n3,1.000000\\n", encoding="utf-8")
    (output / "report.json").write_text("{}", encoding="utf-8")
    return {"measurements": {}, "payload": {"rows": 3},
            "artifacts": [{"kind": "dataset", "path": "processed.csv"},
                          {"kind": "report", "path": "report.json"}]}
'''


class FixtureRuntime:
    def __init__(self,coder_source=VALID_ETC_WORKLOAD):
        self.prompts={}
        self.coder_source=coder_source

    def run(self, request, progress, cancelled):
        self.prompts[request.role]=request.prompt
        assert not cancelled()
        if request.role=="planner":assert "objective, scope, and change_summary" in request.prompt
        if request.role=="coder":assert "required files object" in request.prompt
        if request.role=="analyst":assert "metrics (an empty object)" in request.prompt
        progress(RuntimeProgress(request.role,"fixture stage completed"))
        if request.role=="planner":return RuntimeResult(json.dumps({"objective":"inspect processing output","scope":"one request","change_summary":"prepare a bounded processing proposal"}),session_id="fixture-plan")
        if request.role=="coder":return RuntimeResult("prepared",files={"workload.py":self.coder_source},session_id="fixture-code")
        return RuntimeResult(json.dumps({"summary":"Code parses; no measured execution is available.","metrics":{},"recommendations":[]}),session_id="fixture-analysis")


def test_processing_request_runs_fixture_pipeline_in_isolated_diff_without_score(platform,tmp_path):
    from agent_platform.application.research_service import ResearchService
    ws=platform.workspaces.create(name="Processing research",slug="processing-research",actor_id="local-user")
    runtime=platform.workspace(ws.id)
    fixture=FixtureRuntime(VALID_ETC_WORKLOAD.replace(b"\n",b"\r\n"))
    service=ResearchService(ws.id,runtime.workbench,tmp_path/"research",fixture,authorized_profile="fixture-acp")
    runs_before=[(item.id,item.status.value) for item in runtime.runs.list(workspace_id=ws.id)]
    req=service.submit("local-user","Inspect a data transform","Processing","fixture-acp",runtime_kind="cli",
        budget={"max_minutes":2,"max_repair_attempts":0},autonomy="propose_only",
        baseline_id="base-v1",data_spec={"dataset_id":"fixture","version":"v1","sha256":"01"*32,"tokenizer":"sentencepiece","expected_outputs":["output/processed.csv","output/report.json"]},idempotency_key="request-key-1")
    assert req["status"]=="PENDING" and req["required_action"]=="" and req["missing_items"]==[]
    assert req["metrics_allowed"] is False and req["evaluation"] is None
    replay=service.submit("local-user","Inspect a data transform","Processing","fixture-acp",runtime_kind="cli",
        budget={"max_minutes":2,"max_repair_attempts":0},autonomy="propose_only",baseline_id="base-v1",
        data_spec={"dataset_id":"fixture","version":"v1","sha256":"01"*32,"tokenizer":"sentencepiece","expected_outputs":["output/processed.csv","output/report.json"]},idempotency_key="request-key-1")
    assert replay["id"]==req["id"] and replay["_idempotent_replay"] is True
    done=service.run_fixture_or_authorized(req["id"])
    assert done["status"]=="SUCCEEDED"
    assert done["report"]["comparability"]=="UNVERIFIED" and done["report"]["measured_run_id"] is None
    assert done["report"]["evidence"]=={"code_check":"passed","source_validation":"static_syntax_and_ast_only",
        "source_executed":False,"runtime_verified":False,"measured_run_id":None,"metrics_available":False}
    assert [item["session_id"] for item in done["agent_sessions"]]==["fixture-plan","fixture-code","fixture-analysis"]
    assert [item["role"] for item in done["agent_sessions"]]==["planner","coder","analyst"]
    assert done["report"].get("metrics",{})=={}
    assert all(item["state"]!="RUNNING" for item in done["stages"])
    assert {item["stage"]:item["state"] for item in done["stages"]}["analyst"]=="SUCCEEDED"
    diff=tmp_path/"research"/req["id"]/"proposed.diff"
    diff_bytes=diff.read_bytes()
    assert diff_bytes and b"FILE workload.py" in diff_bytes
    assert b"\r\n" not in diff_bytes
    assert hashlib.sha256(diff_bytes).hexdigest()==done["report"]["diff_sha256"]
    assert (tmp_path/"research"/req["id"]/"source"/"workload.py").is_file()
    coder_prompt=fixture.prompts["coder"]
    assert '"expected_outputs": ["output/processed.csv", "output/report.json"]' in coder_prompt
    assert '"notebook_type": "ETC"' in coder_prompt and '"official_score": false' in coder_prompt
    assert '"entrypoints": ["preflight(context)", "run(context)"]' in coder_prompt
    from agent_platform.ports.research_outputs import EDITABLE_WORKLOAD_RUNNER_REFERENCE
    assert json.dumps(EDITABLE_WORKLOAD_RUNNER_REFERENCE,sort_keys=True) in coder_prompt
    assert {item["stage"] for item in done["stages"]}>={"plan","prepare_code","check_code","analysis"}
    persisted=platform.workspace(ws.id).workbench.get_request(ws.id,req["id"])
    assert persisted["status"]=="SUCCEEDED" and persisted["report"]==done["report"]
    assert persisted["baseline_id"]=="base-v1" and persisted["data_spec"]["sha256"]=="01"*32
    assert persisted["data_spec"]["expected_outputs"]==["output/processed.csv","output/report.json"]
    assert [(item.id,item.status.value) for item in platform.workspace(ws.id).runs.list(workspace_id=ws.id)]==runs_before


def test_non_python_only_coder_output_fails_in_temporary_sqlite_without_successful_diff(platform,tmp_path):
    from agent_platform.application.research_service import ResearchService

    ws=platform.workspaces.create(name="Empty proposal",slug="empty-proposal",actor_id="local-user")
    runtime=platform.workspace(ws.id)
    runs_before=[(item.id,item.status.value) for item in runtime.runs.list(workspace_id=ws.id)]

    class NoteOnlyRuntime:
        def run(self,request,progress,cancelled):
            progress(RuntimeProgress(request.role,"fixture stage"))
            if request.role=="planner":
                return RuntimeResult('{"objective":"process data","scope":"three rows","change_summary":"write the transform"}')
            if request.role=="coder":return RuntimeResult("note only",files={"note.txt":b"Add a cumulative output."})
            raise AssertionError("Analyst must not run after the required module is rejected")

    service=ResearchService(ws.id,runtime.workbench,tmp_path/"empty-proposal",NoteOnlyRuntime(),authorized_profile="note-only")
    request=service.submit("local-user","Add a cumulative output","Processing","note-only",runtime_kind="cli",
        budget={"max_minutes":1,"max_repair_attempts":0},autonomy="propose_only",baseline_id="base-v1",
        data_spec={"dataset_id":"fixture","sha256":"32"*32,"expected_outputs":["output/processed.csv","output/report.json"]})
    failed=service.run_fixture_or_authorized(request["id"])
    assert failed["status"]=="FAILED" and failed["output_diagnostic"]=={
        "role":"coder","code":"required_module_missing","field":"$.files",
        "expected_type":"root workload.py module","actual_type":"missing"}
    failed_stages={item["stage"]:item["state"] for item in failed["stages"]}
    assert failed_stages["coder"]=="FAILED" and all(state!="RUNNING" for state in failed_stages.values())
    assert failed["report"] is None and failed["stages"][-1]["state"]=="FAILED"
    assert not (tmp_path/"empty-proposal"/request["id"]/"proposed.diff").exists()
    assert [(item.id,item.status.value) for item in runtime.runs.list(workspace_id=ws.id)]==runs_before
    with TestClient(create_app(platform=platform),base_url="http://127.0.0.1",client=("127.0.0.1",50134)) as client:
        api_result=client.get(f"/v1/workspaces/{ws.id}/requests/{request['id']}")
        assert api_result.status_code==200 and api_result.json()["output_diagnostic"]["code"]=="required_module_missing"


def test_editable_workload_static_check_rejects_invalid_sources_in_temporary_sqlite(platform,tmp_path):
    from agent_platform.application.research_service import ResearchService

    cases=[
        ({"workload.py":b"broken !!!\n"},"invalid_python_syntax"),
        ({"workload.py":b"def preflight(context):\n    return {'passed': True}\n"},"missing_required_entrypoint"),
        ({"workload.py":b"def preflight():\n    return {'passed': True}\ndef run(context):\n    return {'measurements': {}, 'artifacts': []}\n"},"invalid_entrypoint_signature"),
        ({"workload.py":VALID_ETC_WORKLOAD,"notes.txt":b"not source"},"unsupported_proposal_path"),
    ]
    ws=platform.workspaces.create(name="Invalid module source",slug="invalid-module-source",actor_id="local-user")
    runtime=platform.workspace(ws.id)
    runs_before=[(item.id,item.status.value) for item in runtime.runs.list(workspace_id=ws.id)]
    for index,(files,code) in enumerate(cases):
        class InvalidWorkloadRuntime:
            def run(self,request,progress,cancelled):
                progress(RuntimeProgress(request.role,"fixture stage"))
                if request.role=="planner":
                    return RuntimeResult('{"objective":"validate module","scope":"one request","change_summary":"bounded code"}')
                if request.role=="coder":return RuntimeResult("module draft",files=files)
                raise AssertionError("Analyst must not run after invalid module source")

        artifact_root=tmp_path/"invalid-modules"/str(index)
        service=ResearchService(ws.id,runtime.workbench,artifact_root,InvalidWorkloadRuntime(),authorized_profile="invalid-module")
        request=service.submit("local-user","Validate a workload module","Processing","invalid-module",runtime_kind="cli",
            budget={"max_minutes":1,"max_repair_attempts":0},autonomy="propose_only",baseline_id="base-v1",
            data_spec={"dataset_id":"fixture","sha256":f"{48+index:02x}"*32,"expected_outputs":["output/report.json"]})
        failed=service.run_fixture_or_authorized(request["id"])
        assert failed["status"]=="FAILED" and failed["output_diagnostic"]["role"]=="coder"
        assert failed["output_diagnostic"]["code"]==code
        assert failed["report"] is None
        assert not (artifact_root/request["id"]/"proposed.diff").exists()
    assert [(item.id,item.status.value) for item in runtime.runs.list(workspace_id=ws.id)]==runs_before


def test_native_coder_contract_matches_generated_workload_loader():
    import re
    from agent_platform.ports.research_outputs import (EDITABLE_WORKLOAD_RUNNER_REFERENCE,
        research_output_schema, research_role_instruction, structured_role_instruction,
        structured_role_prompt, validate_editable_workload_files)

    coder=research_output_schema("coder")
    files=coder["properties"]["files"]
    item=files["items"]
    assert coder["required"]==["files"] and files["minItems"]==1 and files["maxItems"]==100
    assert item["required"]==["path","content"] and item["additionalProperties"] is False
    pattern=item["properties"]["path"]["pattern"]
    assert re.fullmatch(pattern,"workload.py") and re.fullmatch(pattern,"source/helpers/clean.py")
    assert not re.fullmatch(pattern,"notes.txt")
    prompt=structured_role_instruction("coder")
    assert "workload.py" in prompt and "preflight(context)" in prompt and "run(context)" in prompt
    assert "source/" in prompt and "notebook" in prompt and "non-Python" in prompt
    runner_contract=json.dumps(EDITABLE_WORKLOAD_RUNNER_REFERENCE,sort_keys=True)
    generic=research_role_instruction("coder")+"\n\n"+json.dumps({"runner_contract":EDITABLE_WORKLOAD_RUNNER_REFERENCE},sort_keys=True)
    assert runner_contract in structured_role_prompt("coder",generic)
    # The protected loader passes exactly one positional context object; harmless parameter names/defaults remain valid.
    validate_editable_workload_files({"workload.py":b"def preflight(ctx): return {'passed': True}\ndef run(ctx, mode='safe'): return {'measurements': {}, 'artifacts': []}\n"})


def test_invalid_role_output_persists_safe_diagnostics_in_temporary_sqlite(platform,tmp_path):
    from agent_platform.application.research_service import ResearchService

    ws=platform.workspaces.create(name="Malformed research",slug="malformed-research",actor_id="local-user")
    cases=[
        ("not-json-output-sensitive-marker",{"role":"planner","code":"invalid_json","field":"$","decode_position":0}),
        ('{"objective":"output-sensitive-marker"}',{"role":"planner","code":"missing_field","field":"$.scope","expected_type":"string","actual_type":"missing"}),
        ('{"objective":[],"scope":"one request","change_summary":"bounded"}',{"role":"planner","code":"wrong_type","field":"$.objective","expected_type":"string","actual_type":"array"}),
    ]
    request_ids=[]
    for index,(output,expected) in enumerate(cases):
        class InvalidOutputRuntime:
            def run(self,request,progress,cancelled):
                progress(RuntimeProgress(request.role,"fixture stage"))
                return RuntimeResult(output)
        runtime=platform.workspace(ws.id)
        service=ResearchService(ws.id,runtime.workbench,tmp_path/"invalid"/str(index),InvalidOutputRuntime(),authorized_profile="invalid-fixture")
        request=service.submit("local-user","Check a bounded transform","Processing","invalid-fixture",runtime_kind="cli",
            budget={"max_minutes":1,"max_repair_attempts":0},autonomy="propose_only",baseline_id="base-v1",
            data_spec={"dataset_id":"fixture","sha256":"31"*32,"expected_outputs":["processed.csv"]})
        failed=service.run_fixture_or_authorized(request["id"])
        assert failed["status"]=="FAILED" and failed["output_diagnostic"]==expected
        assert failed["stages"][-1]["stage"]=="planner" and failed["stages"][-1]["state"]=="FAILED"
        assert "output-sensitive-marker" not in json.dumps(failed)
        request_ids.append(request["id"])

    with TestClient(create_app(platform=platform),base_url="http://127.0.0.1",client=("127.0.0.1",50133)) as client:
        for request_id,(_,expected) in zip(request_ids,cases):
            persisted=client.get(f"/v1/workspaces/{ws.id}/requests/{request_id}")
            assert persisted.status_code==200
            assert persisted.json()["output_diagnostic"]==expected


def test_research_runtime_rejects_path_escape_and_never_creates_it(platform,tmp_path):
    from agent_platform.application.research_service import ResearchService
    class Traversal(FixtureRuntime):
        def run(self,request,progress,cancelled):
            progress(RuntimeProgress(request.role,"fixture"))
            if request.role=="planner":return RuntimeResult('{"objective":"x","scope":"one request","change_summary":"bounded proposal"}')
            if request.role=="coder":return RuntimeResult("x",files={"../escape.py":b"pass\n"})
            return RuntimeResult('{}')
    ws=platform.workspaces.create(name="Traversal research",slug="traversal-research",actor_id="local-user")
    workbench=platform.workspace(ws.id).workbench
    service=ResearchService(ws.id,workbench,tmp_path/"research",Traversal(),authorized_profile="fixture")
    req=service.submit("local-user","Process fixture","Processing","fixture",runtime_kind="cli",
        budget={"max_minutes":1},autonomy="propose_only",baseline_id="base",data_spec={"dataset_id":"fixture","sha256":"02"*32,"expected_outputs":["processed.csv"]})
    result=service.run_fixture_or_authorized(req["id"])
    assert result["status"]=="FAILED"
    assert not (tmp_path/"research"/"escape.py").exists()


def test_runtime_adapters_use_local_fixtures_with_bounds(tmp_path,monkeypatch):
    request=RuntimeRequest("req_fixture","planner","fixture prompt",tmp_path,timeout_seconds=3)
    code="import json,sys; p=json.load(sys.stdin); print(json.dumps({'text':p['role'],'files':{'x.py':'cGFzczs='}}))"
    cli=HeadlessCliRuntime(sys.executable,("-c",code))
    result=cli.run(request,lambda _:None,lambda:False)
    assert result.text=="planner" and result.files=={"x.py":b"pass;"}
    try:ApiAgentRuntime("https://user:password@example.invalid/path","KEY")
    except ValueError:pass
    else:raise AssertionError("embedded endpoint credentials must be rejected")
    try:ApiAgentRuntime("https://api.example/path?token=secret","KEY")
    except ValueError:pass
    else:raise AssertionError("query credentials must be rejected")
    try:cli.run(request,lambda _:None,lambda:True)
    except RuntimeError as exc:assert "cancelled" in str(exc)
    else:raise AssertionError("a pre-cancelled job must not start")
    limited=HeadlessCliRuntime(sys.executable,("-c","print('x'*100000)"),output_limit=512)
    try:limited.run(request,lambda _:None,lambda:False)
    except ValueError as exc:assert "size limit" in str(exc)
    else:raise AssertionError("oversized CLI output must be terminated")
    timed=HeadlessCliRuntime(sys.executable,("-c","import time;time.sleep(5)"))
    try:timed.run(RuntimeRequest("req_timeout","planner","fixture",tmp_path,timeout_seconds=1),lambda _:None,lambda:False)
    except TimeoutError:pass
    else:raise AssertionError("CLI execution must enforce its timeout")
    acp=AcpAgentRuntime(lambda req,progress,cancelled:RuntimeResult("fixture"))
    assert acp.run(request,lambda _:None,lambda:False).text=="fixture"


def _process_alive(pid):
    """Independent liveness probe, never routed through the adapter's own stop helpers."""
    if os.name == "nt":
        probe = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True)
        return str(pid) in probe.stdout
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def test_runtime_only_reports_a_stopped_attempt_once_the_child_is_confirmed_dead(tmp_path, monkeypatch):
    """A child that survives every stop attempt is an unknown outcome, never a timeout.

    ``taskkill``/``killpg`` and ``Popen.kill`` are stubbed out so the owned fixture child really
    does survive the stop window: the adapter must raise ``RuntimeUncertain`` instead of reporting
    a stopped attempt that may still be running, and this test independently reaps the child.
    """
    pid_file = tmp_path / "survivor.pid"
    code = "import os,sys,time;open(sys.argv[1],'w').write(str(os.getpid()));time.sleep(30)"
    monkeypatch.setattr(HeadlessCliRuntime, "_kill_tree", staticmethod(lambda proc: None))
    monkeypatch.setattr(subprocess.Popen, "kill", lambda self: None)
    runtime = HeadlessCliRuntime(sys.executable, ("-c", code, str(pid_file)))
    request = RuntimeRequest("req_unconfirmed", "planner", "fixture prompt", tmp_path, timeout_seconds=1)
    try:
        runtime.run(request, lambda _: None, lambda: False)
    except RuntimeUncertain:
        pass
    else:
        raise AssertionError("an unconfirmed child stop must not be reported as a stopped attempt")
    pid = int(pid_file.read_text(encoding="utf-8"))
    try:
        assert _process_alive(pid), "the adapter must not claim a stop its fixture child survived"
    finally:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"] if os.name == "nt" else ["kill", "-9", str(pid)],
                       capture_output=True, check=False)
    assert not _process_alive(pid), "the owned fixture child must be reaped by this test"


def test_codex_jsonl_envelope_requires_completed_final_message_and_decodes_files():
    events=[{"type":"thread.started","thread_id":"thread-fixture"},
            {"type":"item.completed","item":{"type":"agent_message","text":json.dumps({"text":"{}","files":{"src/a.py":base64.b64encode(b"pass\n").decode()}})}},
            {"type":"turn.completed"}]
    result=parse_codex_jsonl("\n".join(json.dumps(event) for event in events).encode())
    assert result=={"text":"{}","files":{"src/a.py":base64.b64encode(b"pass\n").decode()},"session_id":"thread-fixture"}
    request=RuntimeRequest("fixture","planner","ping",Path.cwd())
    adapter=CodexCliRuntime("codex.cmd","gpt-6-luna","max")
    assert adapter.model=="gpt-6-luna" and adapter.reasoning_effort=="max"
    try:parse_codex_jsonl(b'{"type":"turn.completed"}\n')
    except ValueError as exc:assert "no completed agent message" in str(exc)
    else:raise AssertionError("incomplete Codex event envelope must not be treated as a response")
    final=json.dumps({"text":"{}","files":{}})
    unfinished=[{"type":"item.completed","item":{"type":"agent_message","text":final}}]
    try:parse_codex_jsonl("\n".join(json.dumps(event) for event in unfinished).encode())
    except ValueError as exc:assert "did not complete cleanly" in str(exc)
    else:raise AssertionError("agent message without a terminal turn event is truncated")
    failed=unfinished+[{"type":"turn.failed","error":{"message":"fixture failure"}}]
    try:parse_codex_jsonl("\n".join(json.dumps(event) for event in failed).encode())
    except ValueError as exc:assert "turn failed" in str(exc)
    else:raise AssertionError("failed turn must not be accepted as success")
    errored=events+[{"type":"error","message":"fixture failure"}]
    try:parse_codex_jsonl("\n".join(json.dumps(event) for event in errored).encode())
    except ValueError as exc:assert "reported an error" in str(exc)
    else:raise AssertionError("error event must not be accepted as success")
    try:parse_codex_jsonl(b'{broken}\n')
    except ValueError as exc:assert "invalid JSONL" in str(exc)
    else:raise AssertionError("malformed event must be rejected")
    try:CodexCliRuntime("codex.cmd","","low")
    except ValueError:pass
    else:raise AssertionError("model choice must be explicit")


def test_codex_typed_research_payload_normalizes_to_runtime_result():
    from agent_platform.ports.research_outputs import ResearchOutputValidationError, research_output_schema

    def assert_strict_objects(schema):
        if isinstance(schema,dict):
            if schema.get("type")=="object":
                properties=schema.get("properties",{})
                assert schema.get("additionalProperties") is False
                assert set(schema.get("required",[]))==set(properties)
                for value in properties.values():assert_strict_objects(value)
            if "items" in schema:assert_strict_objects(schema["items"])
            if isinstance(schema.get("additionalProperties"),dict):assert_strict_objects(schema["additionalProperties"])

    for role in ("planner","coder","analyst"):
        assert_strict_objects(research_output_schema(role))
    planner={"objective":"fixture","scope":"one task","change_summary":"bounded proposal"}
    events=[{"type":"item.completed","item":{"type":"agent_message","text":json.dumps(planner)}},
            {"type":"turn.completed"}]
    result=parse_codex_jsonl("\n".join(json.dumps(event) for event in events).encode(),role="planner")
    assert json.loads(result["text"])==planner and result["files"]=={}

    coder={"files":[{"path":"src/a.py","content":"print('ok')\n"}]}
    events=[{"type":"item.completed","item":{"type":"agent_message","text":json.dumps(coder)}},
            {"type":"turn.completed"}]
    result=parse_codex_jsonl("\n".join(json.dumps(event) for event in events).encode(),role="coder")
    assert result["text"]=="" and base64.b64decode(result["files"]["src/a.py"])==b"print('ok')\n"
    duplicate={"files":[{"path":"secret-file-7.py","content":"a"},{"path":"secret-file-7.py","content":"b"}]}
    events=[{"type":"item.completed","item":{"type":"agent_message","text":json.dumps(duplicate)}},
            {"type":"turn.completed"}]
    try:parse_codex_jsonl("\n".join(json.dumps(event) for event in events).encode(),role="coder")
    except ResearchOutputValidationError as exc:
        assert exc.diagnostic()=={"role":"coder","code":"duplicate_file_path","field":"$.files",
                                  "expected_type":"unique paths","actual_type":"duplicate path"}
        assert "secret-file-7.py" not in json.dumps(exc.diagnostic())
    else:raise AssertionError("duplicate paths must be rejected without echoing filenames")
    analyst_schema=research_output_schema("analyst")
    assert analyst_schema["required"]==["summary","recommendations","metrics"]
    assert analyst_schema["properties"]["metrics"]["additionalProperties"] is False


def test_codex_runtime_uses_explicit_readonly_native_cli_and_parses_final_result(tmp_path,monkeypatch):
    import io
    from agent_platform.infrastructure import agent_runtime
    payload={"objective":"fixture","scope":"one task","change_summary":"bounded proposal"}
    event_stream="\n".join(json.dumps(e) for e in [
        {"type":"thread.started","thread_id":"thread-fixture"},
        {"type":"item.completed","item":{"type":"agent_message","text":json.dumps(payload)}},
        {"type":"turn.completed"}]).encode()
    invoked={}
    class FakeProcess:
        def __init__(self):self.stdout=io.BytesIO(event_stream);self.stderr=io.BytesIO(b"");self.returncode=0
        def poll(self):return self.returncode
    def fake_popen(args,**kwargs):
        invoked.update(args=args,kwargs=kwargs)
        schema_path=Path(args[args.index("--output-schema")+1])
        invoked["schema_path"]=schema_path
        invoked["schema"]=json.loads(schema_path.read_text(encoding="utf-8"))
        return FakeProcess()
    monkeypatch.setattr(agent_runtime.subprocess,"Popen",fake_popen)
    runtime=CodexCliRuntime("codex.exe","gpt-6-luna","max")
    result=runtime.run(RuntimeRequest("fixture","planner","safe fixture prompt",tmp_path),lambda _:None,lambda:False)
    assert json.loads(result.text)==payload and result.files=={} and result.session_id=="thread-fixture"
    args=invoked["args"]
    assert args[:3]==["codex.exe","exec","--json"] and "--ephemeral" in args
    assert args[args.index("--sandbox")+1]=="read-only"
    assert args[args.index("--model")+1]=="gpt-6-luna"
    assert args[args.index("--config")+1]=='model_reasoning_effort="max"'
    assert args[args.index("--output-schema")+1]==str(invoked["schema_path"])
    assert invoked["schema"]["required"]==["objective","scope","change_summary"]
    assert invoked["schema"]["properties"]["objective"]["type"]=="string"
    assert "text" not in invoked["schema"]["properties"] and not invoked["schema_path"].exists()
    assert args[-1].endswith("safe fixture prompt") and invoked["kwargs"]["shell"] is False
    class FailedProcess(FakeProcess):
        def __init__(self):super().__init__();self.returncode=1
    monkeypatch.setattr(agent_runtime.subprocess,"Popen",lambda *_args,**_kwargs:FailedProcess())
    try:runtime.run(RuntimeRequest("fixture","planner","safe fixture prompt",tmp_path),lambda _:None,lambda:False)
    except RuntimeError as exc:assert "status 1" in str(exc)
    else:raise AssertionError("nonzero Codex CLI exit must reject even a complete event stream")

    legacy_payload={"text":"legacy role result","files":{}}
    legacy_stream="\n".join(json.dumps(e) for e in [
        {"type":"item.completed","item":{"type":"agent_message","text":json.dumps(legacy_payload)}},
        {"type":"turn.completed"}]).encode()
    class LegacyProcess(FakeProcess):
        def __init__(self):self.stdout=io.BytesIO(legacy_stream);self.stderr=io.BytesIO(b"");self.returncode=0
    monkeypatch.setattr(agent_runtime.subprocess,"Popen",lambda args,**kwargs:(invoked.update(args=args,kwargs=kwargs) or LegacyProcess()))
    legacy=runtime.run(RuntimeRequest("fixture","custom-role","legacy prompt",tmp_path),lambda _:None,lambda:False)
    assert legacy.text=="legacy role result" and legacy.files=={}
    assert "--output-schema" not in invoked["args"]


def test_codex_coder_uses_strict_array_wire_and_normalizes_files_map(tmp_path,monkeypatch):
    import io
    from agent_platform.infrastructure import agent_runtime
    from agent_platform.ports.research_outputs import research_role_instruction
    wire={"files":[{"path":"workload.py","content":"def preflight(context): return {'passed': True}\ndef run(context): return {'measurements': {}, 'artifacts': []}\n"}]}
    event_stream="\n".join(json.dumps(event) for event in [
        {"type":"item.completed","item":{"type":"agent_message","text":json.dumps(wire)}},
        {"type":"turn.completed"}]).encode()
    observed={}
    class FakeProcess:
        def __init__(self):self.stdout=io.BytesIO(event_stream);self.stderr=io.BytesIO(b"");self.returncode=0
        def poll(self):return self.returncode
    def fake_popen(args,**kwargs):
        observed.update(args=args,kwargs=kwargs)
        schema_path=Path(args[args.index("--output-schema")+1])
        observed["schema"]=json.loads(schema_path.read_text(encoding="utf-8"))
        return FakeProcess()
    monkeypatch.setattr(agent_runtime.subprocess,"Popen",fake_popen)
    generic_prompt=research_role_instruction("coder")+"\n\nPropose a bounded source file."
    result=CodexCliRuntime("codex.exe","gpt-6-luna","max").run(
        RuntimeRequest("coder-fixture","coder",generic_prompt,tmp_path),lambda _:None,lambda:False)
    file_schema=observed["schema"]["properties"]["files"]
    item_schema=file_schema["items"]
    assert file_schema["type"]=="array"
    assert item_schema["properties"]["path"]["type"]=="string"
    assert item_schema["properties"]["path"]["pattern"]==r"^(?:workload\.py|source/.+\.py)$"
    assert item_schema["properties"]["content"]=={"type":"string"}
    assert item_schema["required"]==["path","content"] and item_schema["additionalProperties"] is False
    assert result.text=="" and result.files=={"workload.py":b"def preflight(context): return {'passed': True}\ndef run(context): return {'measurements': {}, 'artifacts': []}\n"}
    native_prompt=observed["args"][-1]
    assert "required files array" in native_prompt
    assert "path (a non-empty relative path string)" in native_prompt and "content (the complete UTF-8 file content string)" in native_prompt
    assert "workload.py" in native_prompt and "preflight(context)" in native_prompt and "run(context)" in native_prompt
    assert "required files object" not in native_prompt and "base64" in native_prompt


def test_api_adapter_sends_only_to_local_fixture_and_keeps_key_out_of_result(monkeypatch,tmp_path):
    observed={}
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            observed["authorization"]=self.headers.get("Authorization")
            self.rfile.read(int(self.headers.get("Content-Length","0")))
            data=json.dumps({"text":"fixture response"}).encode()
            self.send_response(200);self.send_header("Content-Length",str(len(data)));self.end_headers();self.wfile.write(data)
        def log_message(self,*args):pass
    server=ThreadingHTTPServer(("127.0.0.1",0),Handler);thread=Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        monkeypatch.setenv("M4_FIXTURE_KEY","fixture-secret")
        adapter=ApiAgentRuntime(f"http://127.0.0.1:{server.server_port}/agent","M4_FIXTURE_KEY")
        result=adapter.run(RuntimeRequest("req_api","analyst","fixture",tmp_path,timeout_seconds=3),lambda _:None,lambda:False)
        assert result.text=="fixture response" and "fixture-secret" not in result.text
        assert observed["authorization"]=="Bearer fixture-secret"
    finally:
        server.shutdown();server.server_close();thread.join(timeout=2)


def test_interrupted_agent_is_waiting_user_after_recovery_without_replay(platform,tmp_path):
    from agent_platform.application.research_service import ResearchService
    ws=platform.workspaces.create(name="Recovery research",slug="research-recovery",actor_id="local-user")
    workbench=platform.workspace(ws.id).workbench
    service=ResearchService(ws.id,workbench,tmp_path/"recovery",FixtureRuntime(),authorized_profile="fixture-acp")
    req=service.submit("local-user","Process a fixture","Processing","fixture-acp",runtime_kind="cli",
        budget={"max_minutes":2},autonomy="propose_only",baseline_id="base",data_spec={"dataset_id":"fixture","sha256":"03"*32,"expected_outputs":["out.csv"]})
    workbench.update_request_progress(ws.id,req["id"],status="RUNNING",stage="coder",state="RUNNING",detail="simulated interrupted stage")
    recovered=service.recover_interrupted()
    result=workbench.get_request(ws.id,req["id"])
    assert len(recovered)==1 and result["status"]=="WAITING_USER"
    assert "explicitly resume or abandon" in result["required_action"]
    assert result["stages"][-1]["stage"]=="recovery" and result["stages"][-1]["state"]=="WAITING_USER"


def test_pending_agent_request_is_quarantined_on_restart_and_claimed_once(platform,tmp_path):
    from agent_platform.application.research_service import ResearchService
    class CountingRuntime(FixtureRuntime):
        def __init__(self):super().__init__();self.calls=0
        def run(self,*args):self.calls+=1;return super().run(*args)
    ws=platform.workspaces.create(name="Pending research",slug="research-pending-recovery",actor_id="local-user")
    wb=platform.workspace(ws.id).workbench;runtime=CountingRuntime()
    service=ResearchService(ws.id,wb,tmp_path/"pending",runtime,authorized_profile="fixture")
    req=service.submit("local-user","Process a fixture","Processing","fixture",runtime_kind="cli",
        budget={"max_minutes":1},autonomy="propose_only",baseline_id="base",
        data_spec={"dataset_id":"fixture","sha256":"07"*32,"expected_outputs":["out.csv"]},idempotency_key="same-request")
    duplicate=service.submit("local-user","Process a fixture","Processing","fixture",runtime_kind="cli",
        budget={"max_minutes":1},autonomy="propose_only",baseline_id="base",
        data_spec={"dataset_id":"fixture","sha256":"07"*32,"expected_outputs":["out.csv"]},idempotency_key="same-request")
    assert duplicate["id"]==req["id"] and duplicate["_idempotent_replay"] is True
    try:
        service.submit("local-user","Different request text","Processing","fixture",runtime_kind="cli",
            budget={"max_minutes":1},autonomy="propose_only",baseline_id="base",
            data_spec={"dataset_id":"fixture","sha256":"07"*32,"expected_outputs":["out.csv"]},idempotency_key="same-request")
    except ConflictError as exc:assert "different research request" in str(exc)
    else:raise AssertionError("idempotency key reuse for a changed intent must be rejected")
    with ThreadPoolExecutor(max_workers=8) as pool:
        claims=list(pool.map(lambda _:wb.claim_request(ws.id,req["id"]),range(8)))
    assert sum(claims)==1
    assert runtime.calls==0
    third=service.submit("local-user","Run one fixture","Processing","fixture",runtime_kind="cli",
        budget={"max_minutes":1},autonomy="propose_only",baseline_id="base",
        data_spec={"dataset_id":"fixture","sha256":"09"*32,"expected_outputs":["out.csv"]})
    service.run_fixture_or_authorized(third["id"])
    done=service.run_fixture_or_authorized(third["id"])
    assert done["status"]=="SUCCEEDED" and runtime.calls==3
    # Persist both claimed and not-yet-dispatched requests, then exercise real SQLite startup recovery.
    second=service.submit("local-user","Another fixture","Processing","fixture",runtime_kind="cli",
        budget={"max_minutes":1},autonomy="propose_only",baseline_id="base",
        data_spec={"dataset_id":"fixture","sha256":"08"*32,"expected_outputs":["out.csv"]})
    calls_before_restart=runtime.calls
    platform.close()
    from agent_platform.apps.bootstrap import Platform
    from agent_platform.apps.settings import Settings
    restarted=Platform(Settings(catalog_path=platform.catalog.path))
    restarted.initialize()
    try:
        restarted_wb=restarted.workspace(ws.id).workbench
        recovered_pending=restarted_wb.get_request(ws.id,second["id"])
        recovered_running=restarted_wb.get_request(ws.id,req["id"])
        assert recovered_pending["status"]=="WAITING_USER" and recovered_running["status"]=="WAITING_USER"
        assert "does not auto-launch" in recovered_pending["required_action"]
        assert ResearchService(ws.id,wb,tmp_path/"pending",runtime,authorized_profile="fixture").run_fixture_or_authorized(second["id"])["status"]=="WAITING_USER"
    finally:
        restarted.close()
    assert runtime.calls==calls_before_restart


def test_codex_profile_stays_disabled_without_owner_flag_and_needs_native_exe(tmp_path,monkeypatch):
    from agent_platform.apps.settings import Settings
    from agent_platform.apps.bootstrap import _codex_profile
    monkeypatch.delenv("AGENT_CODEX_CLI_ENABLED",raising=False)
    monkeypatch.delenv("AGENT_CODEX_REASONING_EFFORT",raising=False)
    settings=Settings.from_env(project_root=tmp_path)
    assert settings.codex_cli_enabled is False and settings.codex_reasoning_effort=="max"
    assert _codex_profile(settings,lambda _:"C:/fake/codex.exe")== (None,None)
    enabled=Settings(codex_cli_enabled=True)
    assert _codex_profile(enabled,lambda _:None)==(None,None)
    runtime,profile=_codex_profile(enabled,lambda name:"C:/Program Files/Codex/codex.exe" if name=="codex.exe" else None)
    assert profile=="codex-local" and runtime.model=="gpt-6-luna" and runtime.reasoning_effort=="max"
    try:Settings(codex_reasoning_effort="medium",codex_model="gpt-6-sol",codex_cli_enabled=True)
    except ValueError:pass
    else:raise AssertionError("unsupported selected model must not fall back")
    try:Settings(codex_reasoning_effort="low",codex_cli_enabled=True)
    except ValueError:pass
    else:raise AssertionError("the owner-approved Luna profile must use max reasoning effort")


def test_codex_profile_resolves_verified_npm_native_and_rejects_wrapper_only_path(tmp_path):
    import json
    from agent_platform.apps.bootstrap import _codex_profile
    from agent_platform.apps.settings import Settings

    prefix=tmp_path/"npm"
    prefix.mkdir()
    wrapper=prefix/"codex.ps1";wrapper.write_text("wrapper fixture",encoding="utf-8")
    cmd_wrapper=prefix/"codex.cmd";cmd_wrapper.write_text("wrapper fixture",encoding="utf-8")
    package_root=prefix/"node_modules"/"@openai"/"codex"
    package_root.mkdir(parents=True)
    package=("0.155.1","@openai/codex")
    (package_root/"package.json").write_text(json.dumps({"name":package[1],"version":package[0],
        "bin":{"codex":"bin/codex.js"},"optionalDependencies":{
            "@openai/codex-win32-x64":"npm:@openai/codex@0.155.1-win32-x64"}}),encoding="utf-8")
    native_root=package_root/"node_modules"/"@openai"/"codex-win32-x64"
    native_root.mkdir(parents=True)
    (native_root/"package.json").write_text(json.dumps({"name":"@openai/codex","version":"0.155.1-win32-x64",
        "os":["win32"],"cpu":["x64"]}),encoding="utf-8")
    native=native_root/"vendor"/"x86_64-pc-windows-msvc"/"bin"/"codex.exe"
    native.parent.mkdir(parents=True);native.write_bytes(b"MZ fixture")
    paths={"codex.ps1":str(wrapper),"codex.cmd":str(cmd_wrapper),"codex":str(cmd_wrapper)}
    which=lambda name:paths.get(name)
    settings=Settings(codex_cli_enabled=True)

    runtime,profile=_codex_profile(settings,which,windows=True,machine="AMD64")
    assert profile=="codex-local" and runtime.executable==str(native.resolve())
    native.unlink()
    assert _codex_profile(settings,which,windows=True,machine="AMD64")== (None,None)


def test_codex_profile_owner_budget_caps_cannot_be_overridden_by_request(platform,tmp_path):
    from agent_platform.application.research_service import ResearchService
    ws=platform.workspaces.create(name="Budget policy",slug="research-budget-policy",actor_id="local-user")
    service=ResearchService(ws.id,platform.workspace(ws.id).workbench,tmp_path/"cap",FixtureRuntime(),
                            authorized_profile="fixture",max_minutes_cap=5,max_repair_cap=0)
    for budget,autonomy in [({"max_minutes":6,"max_repair_attempts":0},"propose_only"),
                            ({"max_minutes":5,"max_repair_attempts":1},"bounded_repairs")]:
        try:service.submit("local-user","Do bounded work","Processing","fixture",runtime_kind="cli",
            budget=budget,autonomy=autonomy,baseline_id="base",
            data_spec={"dataset_id":"fixture","sha256":"10"*32,"expected_outputs":["out.csv"]})
        except ValueError as exc:assert "owner-configured" in str(exc)
        else:raise AssertionError("request cannot raise the owner policy cap")


def test_agent_tool_permission_pauses_request_for_human_decision(platform,tmp_path):
    from agent_platform.application.research_service import ResearchService
    class PermissionRuntime:
        def run(self,request,progress,cancelled):
            progress(RuntimeProgress("tool_permission","write outside the proposed source root",permission_required=True))
            raise AssertionError("permission response must stop the stage")
    ws=platform.workspaces.create(name="Permission research",slug="research-permission",actor_id="local-user")
    workbench=platform.workspace(ws.id).workbench
    service=ResearchService(ws.id,workbench,tmp_path/"permission",PermissionRuntime(),authorized_profile="fixture")
    req=service.submit("local-user","Process a fixture","Processing","fixture",runtime_kind="cli",
        budget={"max_minutes":2},autonomy="propose_only",baseline_id="base",data_spec={"dataset_id":"fixture","sha256":"04"*32,"expected_outputs":["out.csv"]})
    result=service.run_fixture_or_authorized(req["id"])
    assert result["status"]=="WAITING_USER"
    assert result["required_action"]=="Review the exact requested action and authorize it before continuing."
    assert result["stages"][-1]["state"]=="WAITING_USER"
    action_stage=next(stage for stage in result["stages"] if stage["stage"]=="tool_permission")
    assert action_stage["detail"]=="write outside the proposed source root"
    assert all(stage["state"]!="RUNNING" for stage in result["stages"])
    assert next(stage for stage in result["stages"] if stage["stage"]=="plan")["state"]=="WAITING_USER"


def test_bounded_syntax_repair_obeys_owner_repair_cap(platform,tmp_path):
    from agent_platform.application.research_service import ResearchService
    class OneRepair:
        def __init__(self):self.codes=0
        def run(self,request,progress,cancelled):
            progress(RuntimeProgress(request.role,"fixture stage"))
            if request.role=="planner":return RuntimeResult('{"objective":"repair syntax","scope":"one file","change_summary":"bounded syntax repair"}')
            if request.role=="coder":
                self.codes+=1
                return RuntimeResult("draft",files={"workload.py":b"broken !!!\n" if self.codes==1 else VALID_ETC_WORKLOAD})
            return RuntimeResult('{"summary":"Syntax repair passed; no run evidence.","recommendations":[],"metrics":{}}')
    ws=platform.workspaces.create(name="Repair research",slug="research-repair",actor_id="local-user")
    runtime=OneRepair();workbench=platform.workspace(ws.id).workbench
    service=ResearchService(ws.id,workbench,tmp_path/"repair",runtime,authorized_profile="fixture")
    req=service.submit("local-user","Repair fixture syntax","Processing","fixture",runtime_kind="cli",
        budget={"max_minutes":2,"max_repair_attempts":1},autonomy="bounded_repairs",
        baseline_id="base",data_spec={"dataset_id":"fixture","sha256":"05"*32,"expected_outputs":["out.csv"]})
    done=service.run_fixture_or_authorized(req["id"])
    assert done["status"]=="SUCCEEDED" and runtime.codes==2


def test_confirmed_agent_cancellation_is_persisted_as_cancelled(platform,tmp_path):
    from agent_platform.application.research_service import ResearchService
    class CancelledRuntime:
        def run(self,request,progress,cancelled):raise RuntimeCancelled("cancelled")
    ws=platform.workspaces.create(name="Cancelled research",slug="research-cancelled",actor_id="local-user")
    workbench=platform.workspace(ws.id).workbench
    service=ResearchService(ws.id,workbench,tmp_path/"cancelled",CancelledRuntime(),authorized_profile="fixture")
    req=service.submit("local-user","Cancel research fixture","Processing","fixture",runtime_kind="cli",
        budget={"max_minutes":1},autonomy="propose_only",baseline_id="base",data_spec={"dataset_id":"fixture","sha256":"06"*32,"expected_outputs":["out.csv"]})
    result=service.run_fixture_or_authorized(req["id"])
    assert result["status"]=="CANCELLED" and result["stages"][-1]["state"]=="CANCELLED"
    assert all(stage["state"]!="RUNNING" for stage in result["stages"])
