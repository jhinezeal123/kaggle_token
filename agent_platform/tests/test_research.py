from __future__ import annotations

import json
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread

from fastapi.testclient import TestClient

from agent_platform.apps.api.main import create_app
from agent_platform.ports.agent_runtime import RuntimeCancelled, RuntimePermissionRequired, RuntimeProgress, RuntimeResult
from agent_platform.ports.agent_runtime import RuntimeRequest
from agent_platform.infrastructure.agent_runtime import AcpAgentRuntime, ApiAgentRuntime, HeadlessCliRuntime


def test_request_pins_context_and_persists_explicit_g2_wait(platform):
    with TestClient(create_app(platform=platform),base_url="http://127.0.0.1",client=("127.0.0.1",50132)) as client:
        ws=client.post("/v1/workspaces",json={"name":"Research","slug":"research-g2"}).json()
        base=f"/v1/workspaces/{ws['id']}"
        client.put(base+"/config",json={"baseline":{"experiment_id":"exp-base"},"data":{"version":"v7","sha256":"ab"*32},"evaluation":{"metric":"auc","scope":"fold-1"}})
        response=client.post(base+"/requests",json={"text":"Try a bounded feature change","task_kind":"TRAINING"})
        assert response.status_code==202,response.text
        request=response.json()
        assert request["status"]=="WAITING_USER"
        assert {"agent_profile","runtime_kind","budget_and_autonomy","installed_cli_or_runtime_authorization"}.issubset(request["missing_items"])
        assert request["baseline_id"]=="exp-base" and request["data_spec"]["version"]=="v7"
        assert request["evaluation"]["metric"]=="auc" and request["comparability"]=="UNVERIFIED"
        assert request["context_sha256"] and all(stage["state"] in {"SUCCEEDED","WAITING_USER"} for stage in request["stages"])
        assert "secret" not in json.dumps(request).lower()
        rejected=client.post(base+"/requests",json={"text":"use api_key=fixture_secret_value_12345","task_kind":"TRAINING"})
        assert rejected.status_code==400 and "fixture_secret_value_12345" not in rejected.text
        # Restart-style read through a newly composed workspace store remains SQLite-only/durable.
        assert platform.workspace(ws["id"]).workbench.get_request(ws["id"],request["id"])["id"]==request["id"]


class FixtureRuntime:
    def run(self, request, progress, cancelled):
        assert not cancelled()
        progress(RuntimeProgress(request.role,"fixture stage completed"))
        if request.role=="planner":return RuntimeResult(json.dumps({"objective":"inspect processing output","scope":"one request"}),session_id="fixture-plan")
        if request.role=="coder":return RuntimeResult("prepared",files={"process.py":b"def process(rows):\n    return rows\n"},session_id="fixture-code")
        return RuntimeResult(json.dumps({"summary":"Code parses; no measured execution is available.","metrics":{},"recommendations":[]}),session_id="fixture-analysis")


def test_processing_request_runs_fixture_pipeline_in_isolated_diff_without_score(platform,tmp_path):
    from agent_platform.application.research_service import ResearchService
    ws=platform.workspaces.create(name="Processing research",slug="processing-research",actor_id="local-user")
    runtime=platform.workspace(ws.id)
    service=ResearchService(ws.id,runtime.workbench,tmp_path/"research",FixtureRuntime(),authorized_profile="fixture-acp")
    req=service.submit("local-user","Inspect a data transform","Processing","fixture-acp",runtime_kind="acp",
        budget={"max_minutes":2,"max_repair_attempts":0},autonomy="propose_only",
        baseline_id="base-v1",data_spec={"dataset_id":"fixture","version":"v1","sha256":"01"*32,"expected_outputs":["processed.csv"]})
    assert req["status"]=="PENDING" and req["required_action"]=="" and req["missing_items"]==[]
    assert req["metrics_allowed"] is False and req["evaluation"] is None
    done=service.run_fixture_or_authorized(req["id"])
    assert done["status"]=="SUCCEEDED"
    assert done["report"]["comparability"]=="UNVERIFIED" and done["report"]["measured_run_id"] is None
    assert [item["session_id"] for item in done["agent_sessions"]]==["fixture-plan","fixture-code","fixture-analysis"]
    assert done["report"].get("metrics",{})=={}
    diff=tmp_path/"research"/req["id"]/"proposed.diff"
    assert diff.is_file() and "process.py" in diff.read_text()
    assert (tmp_path/"research"/req["id"]/"source"/"process.py").is_file()
    assert {item["stage"] for item in done["stages"]}>={"plan","prepare_code","check_code","analysis"}


def test_research_runtime_rejects_path_escape_and_never_creates_it(platform,tmp_path):
    from agent_platform.application.research_service import ResearchService
    class Traversal(FixtureRuntime):
        def run(self,request,progress,cancelled):
            progress(RuntimeProgress(request.role,"fixture"))
            if request.role=="planner":return RuntimeResult('{"objective":"x"}')
            if request.role=="coder":return RuntimeResult("x",files={"../escape.py":b"pass\n"})
            return RuntimeResult('{}')
    ws=platform.workspaces.create(name="Traversal research",slug="traversal-research",actor_id="local-user")
    workbench=platform.workspace(ws.id).workbench
    service=ResearchService(ws.id,workbench,tmp_path/"research",Traversal(),authorized_profile="fixture")
    req=service.submit("local-user","Process fixture","Processing","fixture",runtime_kind="acp",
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
    req=service.submit("local-user","Process a fixture","Processing","fixture-acp",runtime_kind="acp",
        budget={"max_minutes":2},autonomy="propose_only",baseline_id="base",data_spec={"dataset_id":"fixture","sha256":"03"*32,"expected_outputs":["out.csv"]})
    workbench.update_request_progress(ws.id,req["id"],status="RUNNING",stage="coder",state="RUNNING",detail="simulated interrupted stage")
    recovered=service.recover_interrupted()
    result=workbench.get_request(ws.id,req["id"])
    assert len(recovered)==1 and result["status"]=="WAITING_USER"
    assert "explicitly resume or abandon" in result["required_action"]
    assert result["stages"][-1]["stage"]=="recovery" and result["stages"][-1]["state"]=="WAITING_USER"


def test_agent_tool_permission_pauses_request_for_human_decision(platform,tmp_path):
    from agent_platform.application.research_service import ResearchService
    class PermissionRuntime:
        def run(self,request,progress,cancelled):
            progress(RuntimeProgress("tool_permission","write outside the proposed source root",permission_required=True))
            raise AssertionError("permission response must stop the stage")
    ws=platform.workspaces.create(name="Permission research",slug="research-permission",actor_id="local-user")
    workbench=platform.workspace(ws.id).workbench
    service=ResearchService(ws.id,workbench,tmp_path/"permission",PermissionRuntime(),authorized_profile="fixture")
    req=service.submit("local-user","Process a fixture","Processing","fixture",runtime_kind="acp",
        budget={"max_minutes":2},autonomy="propose_only",baseline_id="base",data_spec={"dataset_id":"fixture","sha256":"04"*32,"expected_outputs":["out.csv"]})
    result=service.run_fixture_or_authorized(req["id"])
    assert result["status"]=="WAITING_USER"
    assert result["required_action"]=="Review the exact requested action and authorize it before continuing."
    assert result["stages"][-1]["state"]=="WAITING_USER"
    action_stage=next(stage for stage in result["stages"] if stage["stage"]=="tool_permission")
    assert action_stage["detail"]=="write outside the proposed source root"


def test_bounded_syntax_repair_obeys_owner_repair_cap(platform,tmp_path):
    from agent_platform.application.research_service import ResearchService
    class OneRepair:
        def __init__(self):self.codes=0
        def run(self,request,progress,cancelled):
            progress(RuntimeProgress(request.role,"fixture stage"))
            if request.role=="planner":return RuntimeResult('{"objective":"repair syntax","scope":"one file"}')
            if request.role=="coder":
                self.codes+=1
                return RuntimeResult("draft",files={"job.py":b"broken !!!\n" if self.codes==1 else b"def run():\n    return []\n"})
            return RuntimeResult('{"summary":"Syntax repair passed; no run evidence.","recommendations":[]}')
    ws=platform.workspaces.create(name="Repair research",slug="research-repair",actor_id="local-user")
    runtime=OneRepair();workbench=platform.workspace(ws.id).workbench
    service=ResearchService(ws.id,workbench,tmp_path/"repair",runtime,authorized_profile="fixture")
    req=service.submit("local-user","Repair fixture syntax","Processing","fixture",runtime_kind="acp",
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
    req=service.submit("local-user","Cancel research fixture","Processing","fixture",runtime_kind="acp",
        budget={"max_minutes":1},autonomy="propose_only",baseline_id="base",data_spec={"dataset_id":"fixture","sha256":"06"*32,"expected_outputs":["out.csv"]})
    result=service.run_fixture_or_authorized(req["id"])
    assert result["status"]=="CANCELLED" and result["stages"][-1]["state"]=="CANCELLED"
