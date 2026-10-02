"""Durable request admission and isolated, policy-gated research coordination."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import time
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from agent_platform.ports.agent_runtime import AgentRuntime, RuntimeCancelled, RuntimePermissionRequired, RuntimeProgress, RuntimeRequest
from agent_platform.ports.research_outputs import (EDITABLE_WORKLOAD_RUNNER_REFERENCE, ResearchOutputValidationError,
    parse_research_output, research_role_instruction, validate_editable_workload_files)

_ID=re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,119}$")
_TASKS={"TRAINING","EDA","Processing","Testing","Other"}
_SECRET_TEXT=re.compile(r"(?i)(?:bearer\s+[A-Za-z0-9._~+/=-]{16,}|(?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|secret)\s*[:=]\s*[^\s,;]+|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)")
_CREDENTIAL_URL=re.compile(r"(?i)\b(?:https?|ftp)://[^\s\"'<>]+")
_SENSITIVE_URL_PARAMETER={"key","apikey","token","accesstoken","refreshtoken","password","secret","credential","authorization","cookie"}
_SENSITIVE_FIELD_NAMES={"token","accesstoken","refreshtoken","password","secret","credential","credentials","cookie","cookies","apikey","authorization","authheader","authcookie"}


def _has_sensitive_field(value):
    if isinstance(value,dict):
        for key,item in value.items():
            normalized=re.sub(r"[^a-z0-9]","",str(key).casefold())
            if normalized in _SENSITIVE_FIELD_NAMES or normalized.endswith(("token","password","secret","credential","credentials","cookie","cookies","apikey","authorization")):
                return True
            if _has_sensitive_field(item):return True
        return False
    if isinstance(value,list):return any(_has_sensitive_field(item) for item in value)
    if isinstance(value,str):
        if _SECRET_TEXT.search(value):return True
        for match in _CREDENTIAL_URL.finditer(value):
            parsed=urlsplit(match.group(0))
            if parsed.username or parsed.password:return True
            if any(re.sub(r"[^a-z0-9]","",name.casefold()) in _SENSITIVE_URL_PARAMETER
                   for name,_ in parse_qsl(parsed.query,keep_blank_values=True)):
                return True
    return False


class ResearchService:
    def __init__(self, workspace_id: str, workbench, artifact_root: Path, runtime: AgentRuntime | None = None,
                 *, authorized_profile: str | None = None, max_minutes_cap: int | None = None, max_repair_cap: int = 3):
        self.workspace_id=workspace_id
        self.workbench=workbench
        self.artifact_root=Path(artifact_root).resolve()
        self.runtime=runtime
        self.authorized_profile=authorized_profile
        self.max_minutes_cap=max_minutes_cap
        self.max_repair_cap=max_repair_cap

    def submit(self, actor_id: str, text: str, task_kind: str, agent_profile: str = "", *,
               runtime_kind: str = "", endpoint: str = "", credential_env: str = "",
               budget: dict[str, Any] | None = None, autonomy: str = "",
               baseline_id: str = "", data_spec: dict[str, Any] | None = None,
               evaluation: dict[str, Any] | None = None, idempotency_key: str | None = None):
        if not isinstance(text,str) or not text.strip() or len(text)>16000:raise ValueError("Request text is invalid")
        if _has_sensitive_field(text):raise ValueError("Remove credentials or private keys from the request text")
        if task_kind not in _TASKS:raise ValueError("Unsupported research task type")
        if any(not isinstance(item,str) for item in (actor_id,agent_profile,runtime_kind,endpoint,credential_env,autonomy,baseline_id)):
            raise ValueError("Research selection fields must be strings")
        if idempotency_key is not None and (not isinstance(idempotency_key,str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,160}",idempotency_key)):
            raise ValueError("Research request idempotency key is invalid")
        if budget is not None and (not isinstance(budget,dict) or len(json.dumps(budget))>4000):raise ValueError("Budget policy is invalid")
        if budget and set(budget)-{"max_minutes","max_repair_attempts"}:
            raise ValueError("Budget policy contains unsupported fields")
        if budget and (type(budget.get("max_minutes")) is not int or not 1<=budget["max_minutes"]<=120):
            raise ValueError("Budget must specify max_minutes from 1 to 120")
        repairs=(budget or {}).get("max_repair_attempts",0)
        if type(repairs) is not int or not 0<=repairs<=3:raise ValueError("Repair policy must be bounded from 0 to 3 attempts")
        if self.max_minutes_cap is not None and budget and budget["max_minutes"]>self.max_minutes_cap:
            raise ValueError("Research request exceeds the owner-configured time budget cap")
        if repairs>self.max_repair_cap:raise ValueError("Research request exceeds the owner-configured repair cap")
        if autonomy and autonomy not in {"propose_only","bounded_repairs"}:
            raise ValueError("Autonomy must be propose_only or bounded_repairs")
        if runtime_kind=="api" and endpoint:
            parsed=urlsplit(endpoint)
            if parsed.scheme!="https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ValueError("Model endpoint must be an HTTPS URL without embedded credentials or query parameters")
        elif endpoint or credential_env:
            raise ValueError("An API endpoint or credential variable may only be set for an API runtime")
        config=self.workbench.config()
        baseline=baseline_id or config.get("baseline",{}).get("experiment_id","")
        data=data_spec or config.get("data",{})
        eval_spec=evaluation or config.get("evaluation",{})
        for spec in (data,eval_spec):
            serialized=json.dumps(spec,allow_nan=False) if isinstance(spec,dict) else ""
            if not isinstance(spec,dict) or len(serialized)>100_000 or _has_sensitive_field(spec) or _SECRET_TEXT.search(serialized):
                raise ValueError("Pinned data/evaluation contract is invalid or too large")
        if agent_profile and not _ID.fullmatch(agent_profile):raise ValueError("Agent profile identifier is invalid")
        if baseline and not _ID.fullmatch(str(baseline)):raise ValueError("Baseline identifier is invalid")
        if runtime_kind=="api" and credential_env and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}",credential_env):
            raise ValueError("API credential environment variable name is invalid")
        if repairs and autonomy!="bounded_repairs":raise ValueError("Nonzero repair attempts require bounded_repairs autonomy")
        processing=task_kind=="Processing"
        pinned_dataset=(isinstance(data,dict) and bool(data.get("dataset_id") or data.get("name") or data.get("version"))
                        and isinstance(data.get("sha256"),str) and re.fullmatch(r"[a-fA-F0-9]{64}",data["sha256"]))
        pinned_evaluation=(isinstance(eval_spec,dict) and all(isinstance(eval_spec.get(key),str) and eval_spec[key]
                           for key in ("metric","direction","scope")))
        outputs=(data.get("expected_outputs") if isinstance(data,dict) else None)
        output_contract=(isinstance(outputs,list) and 1<=len(outputs)<=50 and all(isinstance(path,str) and path.strip() and len(path)<=240 for path in outputs))
        required={"agent_profile":bool(agent_profile),"runtime_kind":bool(runtime_kind),
                  "model_endpoint":bool(endpoint) if runtime_kind=="api" else True,
                  "credential_env_name":bool(credential_env) if runtime_kind=="api" else True,
                  "budget_and_autonomy":bool(budget) and bool(autonomy),
                  "baseline":bool(baseline),"dataset":pinned_dataset,
                  "evaluation":True if processing else pinned_evaluation,
                  "processing_output_contract":output_contract if processing else True}
        selected=(agent_profile==self.authorized_profile and self.runtime is not None and runtime_kind=="cli")
        if not selected:required["installed_cli_or_runtime_authorization"]=False
        missing=[name for name,ok in required.items() if not ok]
        mode="processing_only" if processing else "measured_evaluation"
        pin={"baseline_id":baseline,"data":data,"evaluation":None if processing else eval_spec,
             "task_kind":task_kind,"mode":mode,"autonomy":autonomy,"budget":budget or {}}
        context_sha=hashlib.sha256(json.dumps(pin,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()
        details={"runtime_kind":runtime_kind,"model_endpoint":endpoint,"credential_env_name":credential_env,
                 "budget":budget or {},"autonomy":autonomy,"baseline_id":baseline,"data_spec":data,
                 "evaluation":None if processing else eval_spec,"metrics_allowed":not processing,
                 "context_sha256":context_sha,"missing_items":missing,
                 "comparability":"UNVERIFIED","report":None}
        stage_rows=[("validate_request","SUCCEEDED","Task contract validated"),
                    ("pin_context","SUCCEEDED",f"Baseline/data/evaluation scope pinned ({context_sha[:12]})"),
                    ("resolve_agent","WAITING_USER" if missing else "PENDING",
                     "Owner selections required: "+", ".join(missing) if missing else "Authorized runtime selected")]
        created=self.workbench.create_request(self.workspace_id,actor_id,text,task_kind,agent_profile,stage_rows,details=details,idempotency_key=idempotency_key)
        if created.get("_idempotent_replay"):
            return created
        if missing:
            owner_action=("Owner must opt in to the local Codex profile in .env.platform with AGENT_CODEX_CLI_ENABLED=true, AGENT_CODEX_MODEL=gpt-6-luna and AGENT_CODEX_REASONING_EFFORT=max, then restart the coordinator. "
                          "The local default cap is 5 minutes and 0 repairs; pin baseline/data/evaluation and resubmit explicitly." if agent_profile=="codex-local" else
                          "Owner must configure and authorize a local agent CLI profile or API runtime; select the profile and model endpoint; set budget/autonomy; pin baseline, dataset and evaluation. For Processing, define expected outputs instead of a score.")
            return self.workbench.update_request_progress(self.workspace_id,created["id"],status="WAITING_USER",
                stage="resolve_agent",state="WAITING_USER",detail="Complete G2 selections: "+", ".join(missing),
                fields={"waiting_reason":"G2 policy, source and evaluation inputs are incomplete.",
                        "required_action":owner_action})
        return self.workbench.update_request_progress(self.workspace_id,created["id"],status="PENDING",
            stage="resolve_agent",state="SUCCEEDED",detail="G2 policy and context pins are complete",
            fields={"waiting_reason":"","required_action":"","missing_items":[]})

    def run_fixture_or_authorized(self, request_id: str, *, cancelled=lambda:False):
        """Run planner/coder/checker/analyst via injected runtime in request-owned storage."""
        req=self.workbench.get_request(self.workspace_id,request_id)
        if req["status"]!="PENDING" or self.runtime is None or req["agent_profile"]!=self.authorized_profile:
            return req
        if not self.workbench.claim_request(self.workspace_id,request_id):return self.workbench.get_request(self.workspace_id,request_id)
        root=(self.artifact_root/request_id).resolve()
        if root.parent!=self.artifact_root:raise ValueError("Request artifact path escaped the platform root")
        source=root/"source";source.mkdir(parents=True,exist_ok=False)
        spec={"text":req["text"],"task_kind":req["task_kind"],"context_sha256":req["context_sha256"],
              "baseline_id":req["baseline_id"],"data_spec":req["data_spec"],"evaluation":req["evaluation"]}
        deadline=time.monotonic()+int(req.get("budget",{}).get("max_minutes",5))*60
        try:
            plan=self._invoke(req,"planner",json.dumps(spec,sort_keys=True),source,cancelled,deadline)
            plan_obj=parse_research_output("planner",plan.text)
            if set(plan_obj)-{"objective","scope","change_summary"} or not isinstance(plan_obj.get("objective"),str) or not isinstance(plan_obj.get("scope"),str):
                raise ValueError("Agent plan must include objective and scope")
            if len(json.dumps(plan_obj))>8000 or _SECRET_TEXT.search(json.dumps(plan_obj)):
                raise ValueError("Agent plan is too large or contains a credential")
            self._record(req,"plan","SUCCEEDED","Validated structured plan",{"plan":plan_obj})
            repair_limit=req.get("budget",{}).get("max_repair_attempts",0) if req.get("autonomy")=="bounded_repairs" else 0
            check_error=""
            for attempt in range(repair_limit+1):
                code_prompt={"plan":plan_obj,"allowed_root":str(source),"attempt":attempt+1,
                             "repair_feedback":check_error,"files_to_return":"complete bounded proposed file set",
                             "pinned_context":{"baseline_id":req["baseline_id"],"data_spec":req["data_spec"],
                                 "evaluation":req["evaluation"],
                                 "expected_outputs":req["data_spec"].get("expected_outputs",[]),
                                 "notebook_type":"TRAINING" if req["task_kind"]=="TRAINING" else "ETC",
                                 "official_score":False},
                             "editable_workload":{"path":"workload.py",
                                 "entrypoints":["preflight(context)","run(context)"],
                                 "helper_python_modules":"source/*.py",
                                 "run_result":{"measurements":"empty for ETC; only registered values for TRAINING",
                                     "artifacts":"list of required output files under context['output_dir']"}}}
                if req["task_kind"]=="Processing":
                    code_prompt["runner_contract"]=EDITABLE_WORKLOAD_RUNNER_REFERENCE
                code=self._invoke(req,"coder",json.dumps(code_prompt,sort_keys=True),source,cancelled,deadline)
                changes=self._files(code)
                for relative,content in changes.items():
                    if _SECRET_TEXT.search(content.decode("utf-8",errors="ignore")):
                        raise ValueError("Proposed code appears to contain a credential or private key")
                    target=(source/relative).resolve()
                    if source not in target.parents or target.is_symlink() or not target.parent.resolve().is_relative_to(source):raise ValueError("Agent diff contains an unsafe path")
                try:
                    validate_editable_workload_files(changes)
                    for relative,content in changes.items():
                        compile(content,relative,"exec")
                except ResearchOutputValidationError as exc:
                    check_error=(f"Required workload validation failed ({exc.code}). Return a complete workload.py "
                                 "with preflight(context) and run(context), plus only optional Python helpers under source/.")
                    if attempt>=repair_limit:raise
                    continue
                except (SyntaxError,UnicodeDecodeError) as exc:
                    line=exc.lineno if isinstance(exc,SyntaxError) else 0
                    filename=Path(exc.filename or "workload.py").name if isinstance(exc,SyntaxError) else "workload.py"
                    check_error=f"Python syntax check failure in {filename}, line {line}: {exc.msg if isinstance(exc,SyntaxError) else 'invalid text encoding'}"
                    if attempt>=repair_limit:raise ValueError("Isolated Python syntax check failed") from exc
                    continue
                for relative,content in changes.items():
                    target=(source/relative).resolve()
                    target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(content)
                break
            files=list(source.rglob("*.py"));size=sum(candidate.stat().st_size for candidate in files)
            if size>2_000_000:raise ValueError("Isolated proposed source exceeds the 2 MB limit")
            for candidate in files:
                if candidate.is_symlink() or source not in candidate.resolve().parents:
                    raise ValueError("Isolated code tree contains a symlink or escaped file")
            diff_files={candidate.relative_to(source).as_posix():candidate.read_bytes() for candidate in source.rglob("*.py")}
            patch="\n".join(f"FILE {name}\n"+data.decode("utf-8").replace("\r\n","\n").replace("\r","\n") for name,data in sorted(diff_files.items()))
            if not patch.strip():
                raise ResearchOutputValidationError("coder","empty_proposal_diff","$.files",
                    expected_type="non-empty Python source diff",actual_type="empty diff")
            patch_bytes=patch.encode("utf-8")
            patch_path=root/"proposed.diff";patch_path.write_bytes(patch_bytes)
            diff_digest=hashlib.sha256(patch_bytes).hexdigest()
            self._record(req,"prepare_code","SUCCEEDED","Changes saved in request-isolated source",{"diff_path":str(patch_path.relative_to(self.artifact_root)),"diff_sha256":diff_digest,"files":sorted(changes)})
            self._record(req,"check_code","SUCCEEDED","Python compile check passed")
            analysis=self._invoke(req,"analyst",json.dumps({"plan":plan_obj,"diff":patch,"run_evidence":None},sort_keys=True),source,cancelled,deadline)
            report=parse_research_output("analyst",analysis.text)
            if set(report)-{"summary","recommendations","metrics"} or not isinstance(report.get("summary"),str) or not isinstance(report.get("recommendations",[]),list):
                raise ValueError("Agent analysis must include a summary and recommendation list")
            if len(report["summary"])>8000 or len(report.get("recommendations",[]))>50 or any(not isinstance(item,str) or len(item)>1000 for item in report.get("recommendations",[])):
                raise ValueError("Agent analysis exceeds its bounded report schema")
            if _SECRET_TEXT.search(json.dumps(report)):
                raise ValueError("Analysis appears to contain a credential or private key")
            if report.get("metrics",{}) not in ({},None):
                raise ValueError("Metrics require a measured run result; no run evidence is available")
            report["evidence"]={"code_check":"passed","source_validation":"static_syntax_and_ast_only",
                                "source_executed":False,"runtime_verified":False,
                                "measured_run_id":None,"metrics_available":False}
            report["comparability"]="UNVERIFIED";report["measured_run_id"]=None
            report["code_diff"]=str(patch_path.relative_to(self.artifact_root))
            report["diff_sha256"]=diff_digest
            return self.workbench.update_request_progress(self.workspace_id,request_id,status="SUCCEEDED",stage="analysis",state="SUCCEEDED",detail="Evidence report saved; no run outcome inferred",fields={"report":report,"comparability":"UNVERIFIED"})
        except RuntimePermissionRequired:
            return self.workbench.update_request_progress(self.workspace_id,request_id,status="WAITING_USER",stage="permission",state="WAITING_USER",detail="Agent requested a permission decision.",fields={"waiting_reason":"Agent requested permission for an action.","required_action":"Review the exact requested action and authorize it before continuing."})
        except RuntimeCancelled:
            return self.workbench.update_request_progress(self.workspace_id,request_id,status="CANCELLED",stage="research",state="CANCELLED",detail="Agent cancellation was confirmed by the local runtime.",fields={"waiting_reason":"The local agent attempt was cancelled."})
        except ResearchOutputValidationError as exc:
            return self.workbench.update_request_progress(self.workspace_id,request_id,status="FAILED",stage=exc.role,state="FAILED",
                detail=f"{exc.role} output rejected ({exc.code}).",fields={"waiting_reason":"A research role returned output that failed its declared contract.",
                "output_diagnostic":exc.diagnostic()})
        except Exception as exc:
            return self.workbench.update_request_progress(self.workspace_id,request_id,status="FAILED",stage="research",state="FAILED",detail=f"Research stage failed ({type(exc).__name__}); review the request and retry explicitly.",fields={"waiting_reason":"Research stage failed; inspect persisted stage details."})

    def recover_interrupted(self):
        """Quarantine a crashed in-flight agent for explicit owner review; never replay it."""
        recovered=[]
        for item in self.workbench.list_requests(limit=500):
            if item.get("workspace_id")==self.workspace_id and item.get("status") in {"RUNNING","PENDING"}:
                was_running=item.get("status")=="RUNNING"
                recovered.append(self.workbench.update_request_progress(self.workspace_id,item["id"],
                    status="WAITING_USER",stage="recovery",state="WAITING_USER",
                    detail="The coordinator restarted during agent work; no stage was replayed." if was_running else "The coordinator restarted before agent dispatch; pending work was not replayed.",
                    fields={"waiting_reason":"Agent session outcome is uncertain after restart." if was_running else "Pending request was preserved but not dispatched after restart.",
                            "required_action":"Review the saved diff and stage log, then explicitly resume or abandon this request." if was_running else "Review the request and submit it again explicitly; the coordinator does not auto-launch stored agent requests."}))
        return recovered

    def _invoke(self, req, role, prompt, workdir, cancelled, deadline):
        def progress(event: RuntimeProgress):
            if event.permission_required:
                self._record(req,event.stage,"WAITING_USER",event.message)
                raise RuntimePermissionRequired("Agent requested a user permission decision")
            self._record(req,event.stage,"RUNNING",event.message)
        remaining=int(deadline-time.monotonic())
        if remaining<=0:raise TimeoutError("Research request exceeded its policy time budget")
        instruction=research_role_instruction(role)
        role_prompt=(f"{instruction}\n\n" if instruction else "")+prompt
        result=self.runtime.run(RuntimeRequest(req["id"],role,role_prompt,workdir,timeout_seconds=remaining),progress,cancelled)
        if result.session_id:
            if len(result.session_id)>256 or _SECRET_TEXT.search(result.session_id):raise ValueError("Agent session identifier is invalid")
            current=self.workbench.get_request(self.workspace_id,req["id"])
            sessions=list(current.get("agent_sessions",[]));sessions.append({"role":role,"session_id":result.session_id})
            self._record(req,f"{role}_session","SUCCEEDED","Agent session identity persisted",{"agent_sessions":sessions})
        self._record(req,role,"SUCCEEDED",f"{role} role completed")
        return result

    def _record(self, req,stage,state,detail,fields=None):
        if not isinstance(stage,str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}",stage):stage="agent_progress"
        safe_detail=_SECRET_TEXT.sub("[redacted credential]",str(detail))[:1000]
        return self.workbench.update_request_progress(self.workspace_id,req["id"],status="RUNNING",stage=stage,state=state,detail=safe_detail,fields=fields)

    @staticmethod
    def _files(result):
        if not result.files or len(result.files)>100:raise ValueError("Code preparation must return 1 to 100 files")
        total=0
        for path,content in result.files.items():
            p=Path(path)
            if p.is_absolute() or ".." in p.parts or not p.parts or not isinstance(content,bytes):raise ValueError("Agent diff contains an invalid path or content")
            total+=len(content)
        if total>2_000_000:raise ValueError("Agent diff exceeds the 2 MB request limit")
        return result.files
