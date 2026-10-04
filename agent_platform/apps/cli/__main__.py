from __future__ import annotations
import argparse, json, os, sys, time
from pathlib import Path
from agent_platform.sdk.client import ApiClient, ApiError

_JSON_ERRORS=False
class CLIParser(argparse.ArgumentParser):
    def error(self,message):
        if _JSON_ERRORS:print(json.dumps({"error":message,"exit_code":2}),file=sys.stdout);raise SystemExit(2)
        super().error(message)

def read_config(project):
    config = project / ".runtime" / "ailab.json"
    try:
        value=json.loads(config.read_text(encoding="utf-8"))
        if not isinstance(value,dict):raise ValueError("configuration root must be a JSON object")
        return value
    except FileNotFoundError: return {}
    except (ValueError, OSError) as exc: raise RuntimeError(f"Invalid project CLI config {config}: {exc}")

def save_config(project,value):
    config=project/".runtime"/"ailab.json";config.parent.mkdir(parents=True, exist_ok=True)
    tmp = config.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, config)

def read_json_file(path, label):
    """Read exactly one JSON object from disk, before any HTTP call is attempted.

    The server validates every declared field, path and provenance value; the CLI
    only refuses a missing, unreadable, undecodable, malformed or non-object file
    locally so an invalid scope or spec can never reach the API or write scoped user
    data.
    """
    try: text=path.read_text(encoding="utf-8")
    except FileNotFoundError: raise RuntimeError(f"{label} file not found: {path}")
    except UnicodeDecodeError as exc: raise RuntimeError(f"{label} file is not valid UTF-8 text: {path}: {exc}")
    except OSError as exc: raise RuntimeError(f"{label} file cannot be read: {path}: {exc}")
    try: value=json.loads(text)
    except ValueError as exc: raise RuntimeError(f"{label} file is not valid JSON: {path}: {exc}")
    if not isinstance(value,dict): raise RuntimeError(f"{label} file must contain one JSON object")
    return value

def parser():
    p = CLIParser(prog="ailab", description="Project-scoped AI Lab API client")
    p.add_argument("--json", action="store_true", help="emit JSON")
    p.add_argument("--api", help="API base URL (saved only when requested with config set)")
    p.add_argument("--workspace", help="workspace ID; otherwise uses project-local selection")
    p.add_argument("--project",type=Path,help="explicit repository root containing agent_platform")
    sub = p.add_subparsers(dest="group", required=True)
    sub.add_parser("status")
    accounts=sub.add_parser("accounts").add_subparsers(dest="action",required=True)
    accounts.add_parser("list", help="operator-only global cached account inventory")
    account_refresh=accounts.add_parser("refresh");account_refresh.add_argument("account_ref")
    account_refresh_status=accounts.add_parser("refresh-status");account_refresh_status.add_argument("job_id")
    accounts.add_parser("workspace", help="scoped: accounts granted to the selected workspace")
    accounts_grant=accounts.add_parser("grant", help="scoped: coordinator owner grants one exact account")
    accounts_grant.add_argument("account_ref")
    accounts_revoke=accounts.add_parser("revoke", help="scoped: coordinator owner revokes one exact grant")
    accounts_revoke.add_argument("account_ref")
    kgate=sub.add_parser("kaggle").add_subparsers(dest="action",required=True)
    kgate.add_parser("gate-status")
    verify=kgate.add_parser("verify");verify.add_argument("account_ref")
    gate=kgate.add_parser("gate-configure");gate.add_argument("account_ref")
    gate.add_argument("--max-runs",type=int,default=2)
    gate.add_argument("--max-runtime-seconds",type=int,default=900)
    gate.add_argument("--max-package-bytes",type=int,default=1_000_000)
    gate.add_argument("--target-python",help="pin an observed Kaggle Python version after an authorized runtime probe")
    gate.add_argument("--enable",action="store_true",help="enable the local policy only after separate owner approval")
    gate.add_argument("--authorize-launch",action="store_true",help="authorize bounded launches only after separate owner approval")
    custom=kgate.add_parser("custom",help="owner-declared project recipe allowance on a private CPU kernel")
    custom_sub=custom.add_subparsers(dest="custom_action",required=True)
    custom_status=custom_sub.add_parser("status",help="read the saved custom allowance; never a permission by itself")
    custom_status.add_argument("--account-ref")
    custom_configure=custom_sub.add_parser("configure",help="save the exact custom allowance, disabled unless both flags are given")
    custom_configure.add_argument("account_ref")
    custom_configure.add_argument("--username",required=True)
    custom_configure.add_argument("--recipe",dest="allowed_recipes",action="append",required=True,
                                  help="one exact project.<identifier> recipe; repeat for up to the declared maximum")
    custom_configure.add_argument("--target-python",help="repeat only the Python the verified runtime profile already proved")
    custom_configure.add_argument("--accelerator",help="only if the composed adapter declares one; CPU is its own default")
    custom_configure.add_argument("--max-runs",type=int,default=1)
    custom_configure.add_argument("--max-runtime-seconds",type=int,default=900)
    custom_configure.add_argument("--max-package-bytes",type=int,default=1_000_000)
    custom_configure.add_argument("--max-input-bytes",type=int,default=1_000_000)
    custom_configure.add_argument("--max-output-bytes",type=int,default=1_000_000)
    custom_configure.add_argument("--enable",action="store_true",help="requires --authorize-launch as well")
    custom_configure.add_argument("--authorize-launch",action="store_true",help="requires --enable as well")
    ws = sub.add_parser("workspace").add_subparsers(dest="action", required=True)
    ws.add_parser("list")
    create = ws.add_parser("create"); create.add_argument("name"); create.add_argument("slug"); create.add_argument("--description", default="")
    use = ws.add_parser("use"); use.add_argument("workspace_id")
    add_owner = ws.add_parser("add-owner", help="offline: associate the configured coordinator owner with an existing workspace")
    add_owner.add_argument("--login", required=True, help="must equal AGENT_TAILSCALE_OWNER_LOGIN")
    add_owner.add_argument("--confirm", action="store_true")
    experiment=sub.add_parser("experiment").add_subparsers(dest="action",required=True)
    experiment_create=experiment.add_parser("create",help="scoped: create one experiment from a single caller JSON object file")
    experiment_create.add_argument("--file",required=True,type=Path,help="path to one JSON object with the experiment fields the API accepts")
    resource=sub.add_parser("resource").add_subparsers(dest="action",required=True)
    resource_show=resource.add_parser("show",help="scoped: read one workspace resource section (baseline, data, evaluation)")
    resource_show.add_argument("name",choices=["baseline","data","evaluation"])
    resource_set=resource.add_parser("set",help="scoped: replace one workspace resource section from a JSON object file")
    resource_set.add_argument("name",choices=["baseline","data","evaluation"])
    resource_set.add_argument("--file",required=True,type=Path,help="path to one JSON object that replaces this resource section")
    config = sub.add_parser("config"); config.add_argument("--set-api")
    ask = sub.add_parser("ask"); ask.add_argument("text"); ask.add_argument("--type", default="TRAINING", choices=["TRAINING","EDA","Processing","Testing","Other"]); ask.add_argument("--agent-profile", default="")
    ask.add_argument("--max-minutes",type=int,default=5);ask.add_argument("--autonomy",choices=["propose_only","bounded_repairs"],default="propose_only");ask.add_argument("--max-repair-attempts",type=int,default=0)
    requests=sub.add_parser("requests").add_subparsers(dest="action",required=True)
    request_list=requests.add_parser("list");request_list.add_argument("--limit",type=int,default=100)
    request=sub.add_parser("request").add_subparsers(dest="action",required=True)
    request_show=request.add_parser("show");request_show.add_argument("request_id")
    request_executions=request.add_parser("executions",help="scoped: one page of persisted measured execution facts for a request")
    request_executions.add_argument("request_id");request_executions.add_argument("--reference-run-id");request_executions.add_argument("--after");request_executions.add_argument("--limit",type=int,default=25)
    runs = sub.add_parser("runs").add_subparsers(dest="action", required=True)
    listing = runs.add_parser("list"); listing.add_argument("--watch", action="store_true"); listing.add_argument("--interval",type=float,default=3.0)
    run = sub.add_parser("run").add_subparsers(dest="action", required=True)
    start=run.add_parser("start"); start.add_argument("experiment_id"); start.add_argument("--provider",choices=["local","kaggle"],default="local"); start.add_argument("--account-ref"); start.add_argument("--steps",type=int); start.add_argument("--seed",type=int); start.add_argument("--preflight",action=argparse.BooleanOptionalAction,default=None); start.add_argument("--task-subtype",choices=["Training","EDA","Processing","Testing","Other"]); start.add_argument("--idempotency-key")
    show=run.add_parser("show"); show.add_argument("run_id")
    resume=run.add_parser("resume");resume.add_argument("run_id");resume.add_argument("--additional-steps",type=int,default=40);resume.add_argument("--idempotency-key")
    diff=run.add_parser("diff");diff.add_argument("older_run_id");diff.add_argument("newer_run_id")
    logs=run.add_parser("logs"); logs.add_argument("run_id"); logs.add_argument("--after", type=int, default=0); logs.add_argument("--follow", action="store_true"); logs.add_argument("--interval",type=float,default=2.0)
    follow=run.add_parser("follow");follow.add_argument("run_id");follow.add_argument("--after",type=int,default=0);follow.add_argument("--interval",type=float,default=2.0)
    artifacts=run.add_parser("artifacts");artifacts.add_argument("run_id")
    artifact=run.add_parser("artifact");artifact.add_argument("run_id");artifact.add_argument("artifact_id");artifact.add_argument("--output",required=True,type=Path)
    comments=run.add_parser("comments");comments.add_argument("run_id")
    cancel=run.add_parser("cancel"); cancel.add_argument("run_id")
    note=run.add_parser("note"); note.add_argument("run_id"); note.add_argument("text")
    comment=run.add_parser("comment"); comment.add_argument("run_id"); comment.add_argument("text")
    approve=run.add_parser("accept-proposal");approve.add_argument("request_id");approve.add_argument("--idempotency-key",required=True)
    notion=sub.add_parser("notion").add_subparsers(dest="action",required=True)
    notion.add_parser("status")
    notion_configure=notion.add_parser("configure");notion_configure.add_argument("parent_page_id")
    notion_initialize=notion.add_parser("initialize");notion_initialize.add_argument("--confirm-absent",action="store_true")
    notion_sync=notion.add_parser("sync");notion_sync.add_argument("--confirm-absent-run")
    notion_logs_status=notion.add_parser("logs-status", help="scoped: cached Notion log-mirror state for one run")
    notion_logs_status.add_argument("run_id")
    notion_logs_sync=notion.add_parser("logs-sync", help="scoped owner: queue this run's log delta for Notion")
    notion_logs_sync.add_argument("run_id")
    notion_logs_absent=notion.add_parser("logs-confirm-absent", help="scoped owner: confirm an ambiguous log batch is absent")
    notion_logs_absent.add_argument("run_id")
    notion_logs_absent.add_argument("--reason", required=True, help="bounded, single-line, non-sensitive recovery reason")
    notion_notes_status=notion.add_parser("notes-status", help="scoped: cached imported team-notes state for one run")
    notion_notes_status.add_argument("run_id")
    notion_notes_history=notion.add_parser("notes-history", help="scoped: cached observed team-notes revisions for one run")
    notion_notes_history.add_argument("run_id")
    notion_notes_history.add_argument("--after",type=int,default=0,help="highest revision already seen (0 for the oldest page)")
    notion_notes_history.add_argument("--limit",type=int,default=20,help="page size, 1-100")
    notion_notes_refresh=notion.add_parser("notes-refresh", help="scoped owner: queue one bounded team-notes import for this run")
    notion_notes_refresh.add_argument("run_id")
    member=sub.add_parser("member").add_subparsers(dest="action",required=True)
    member_work=member.add_parser("work",help="foreground: claim this project's member-local stage jobs on this machine and run each one once")
    member_work.add_argument("--profile",default="",help="the local agent CLI profile this project is configured with")
    serve=sub.add_parser("serve"); serve.add_argument("--host", default="127.0.0.1"); serve.add_argument("--port", type=int, default=8780)
    return p

def emit(value, as_json):
    if as_json: print(json.dumps(value, ensure_ascii=False, indent=2, default=str)); return
    if isinstance(value, list):
        if not value: print("No records."); return
        for row in value:
            if isinstance(row, dict): print("\t".join(str(row.get(k,"")) for k in ("id","name","status","created_at","waiting_reason")))
            else: print(row)
    elif isinstance(value, dict):
        for key, val in value.items(): print(f"{key}: {val}")
    else: print(value)

def fail(message,as_json):
    if as_json:print(json.dumps({"error":str(message),"exit_code":2}),file=sys.stdout)
    else:print(str(message),file=sys.stderr)
    return 2

def main(argv=None):
    argv=list(sys.argv[1:] if argv is None else argv)
    # Project-wide switches are accepted before or after the command.
    global _JSON_ERRORS
    _JSON_ERRORS="--json" in argv[:argv.index("--")] if "--" in argv else "--json" in argv
    globals_={}; normalized=[]; i=0
    while i<len(argv):
        token=argv[i]
        if token=="--":normalized.extend(argv[i:]);break
        if token=="--json":globals_["json"]=True;i+=1
        elif token in {"--api","--workspace","--project"}:
            if i+1>=len(argv) or argv[i+1]=="--":return fail(f"{token} requires a value",_JSON_ERRORS)
            globals_[token[2:].replace("-","_")]=argv[i+1];i+=2
        elif token.startswith("--api=") or token.startswith("--workspace=") or token.startswith("--project="):
            name,value=token[2:].split("=",1);globals_[name.replace("-","_")]=value;i+=1
        else:normalized.append(token);i+=1
    prefix=sum((["--"+name.replace("_","-"),str(value)] for name,value in globals_.items() if name!="json"),[])
    if globals_.get("json"):prefix.insert(0,"--json")
    argv=prefix+normalized
    try: args = parser().parse_args(argv)
    except SystemExit as exc:return int(exc.code)
    project=(Path(args.project) if args.project else Path.cwd()).resolve()
    if not (project/"agent_platform").is_dir():return fail("Run this command from the project root or pass --project <root>.",args.json)
    config_path=project/".runtime"/"ailab.json"
    if args.group == "kaggle":
        try:
            from agent_platform.apps.bootstrap import kaggle_gate_status,verify_kaggle_account,configure_kaggle_gate
            from agent_platform.apps.settings import Settings
            settings=Settings.from_env(project_root=project)
            if args.action=="gate-status":
                result=kaggle_gate_status(project,settings.catalog_path,settings.kaggle_account_root)
            elif args.action=="verify":
                result=verify_kaggle_account(project,settings.catalog_path,args.account_ref,settings.kaggle_account_root)
            elif args.action=="custom":
                # The owner-declared custom allowance, through the same adapter the approval path reads:
                # status is a pure read, configure saves exactly what the adapter validated.
                from agent_platform.apps.bootstrap import build_kaggle_gate
                gate=build_kaggle_gate(project,settings.catalog_path,settings.kaggle_account_root)
                if args.custom_action=="status":
                    result=gate.custom_status(args.account_ref)
                else:
                    # A stated accelerator is passed only where the composed adapter declares one, so
                    # a coordinator whose adapter predates it keeps its default instead of erroring.
                    extra={}
                    if args.accelerator:
                        import inspect
                        if "accelerator" not in inspect.signature(gate.configure_custom).parameters:
                            return fail("This coordinator's Kaggle adapter cannot set an accelerator yet.",args.json)
                        extra["accelerator"]=args.accelerator
                    result=gate.configure_custom(args.account_ref,args.username,
                        allowed_recipes=list(args.allowed_recipes),target_python=args.target_python,
                        enable=args.enable,launch_authorized=args.authorize_launch,max_runs=args.max_runs,
                        max_runtime_seconds=args.max_runtime_seconds,max_package_bytes=args.max_package_bytes,
                        max_input_bytes=args.max_input_bytes,max_output_bytes=args.max_output_bytes,**extra)
            else:
                result=configure_kaggle_gate(project,settings.catalog_path,args.account_ref,
                    account_root=settings.kaggle_account_root,
                    max_runs=args.max_runs,max_runtime_seconds=args.max_runtime_seconds,
                    max_package_bytes=args.max_package_bytes,target_python=args.target_python,
                    enable=args.enable,launch_authorized=args.authorize_launch)
        except (OSError,RuntimeError,ValueError,TypeError) as exc:return fail(exc,args.json)
        emit(result,args.json);return 0
    if args.group == "serve":
        try:
            import ipaddress
            try:
                loopback = ipaddress.ip_address(args.host).is_loopback
            except ValueError:
                loopback = args.host.strip().lower() == "localhost"
            if not loopback:
                raise ValueError("serve binds a loopback host only; publish the coordinator through Tailscale Serve")
            import uvicorn
            from agent_platform.apps.api.main import create_app
            from agent_platform.apps.settings import Settings
            uvicorn.run(create_app(settings=Settings.from_env(project_root=project)), host=args.host, port=args.port, proxy_headers=False)
            return 0
        except KeyboardInterrupt:return 130
        except (OSError,RuntimeError,ValueError) as exc:return fail(exc,args.json)
    if args.group == "workspace" and args.action == "add-owner":
        # Offline, direct-catalog association. Runs only in local mode, before shared mode.
        if not args.confirm: return fail("add-owner requires --confirm", args.json)
        if not args.workspace: return fail("add-owner requires --workspace <id>", args.json)
        try:
            from agent_platform.apps.settings import Settings, canonical_tailscale_login, tailscale_actor_id
            from agent_platform.infrastructure.persistence.catalog import Catalog
            from agent_platform.ports.errors import ApplicationError
            settings=Settings.from_env(project_root=project)
            if settings.auth_mode != "local":
                return fail("add-owner runs only in local mode, before shared mode is enabled", args.json)
            login=canonical_tailscale_login(args.login)
            if not settings.tailscale_owner_login or login != settings.tailscale_owner_login:
                return fail("add-owner requires the configured AGENT_TAILSCALE_OWNER_LOGIN", args.json)
            if not Path(settings.catalog_path).is_file():
                return fail("No platform catalog found; initialize the coordinator before associating an owner", args.json)
            catalog=Catalog(settings.catalog_path, busy_timeout_ms=settings.busy_timeout_ms)
            catalog.authorize(args.workspace, settings.local_user, owner=True)
            catalog.ensure_user(tailscale_actor_id(login), login)
            catalog.add_owner_membership(args.workspace, tailscale_actor_id(login))
            result={"workspace_id":args.workspace,"user_id":tailscale_actor_id(login),"role":"owner","auth_mode":settings.auth_mode}
        except ApplicationError as exc:
            return fail(f"{type(exc).__name__}: {exc}", args.json)
        except (OSError,RuntimeError,ValueError) as exc:return fail(exc,args.json)
        emit(result,args.json);return 0
    try:cfg=read_config(project)
    except RuntimeError as exc:return fail(exc,args.json)
    if args.group == "config":
        if args.set_api:
            cfg["api_url"] = args.set_api.rstrip("/"); save_config(project,cfg)
        emit(cfg, args.json); return 0
    client = ApiClient(args.api or cfg.get("api_url"), session=os.environ.get("AGENT_PLATFORM_SESSION"), csrf=os.environ.get("AGENT_PLATFORM_CSRF"))
    workspace = args.workspace or cfg.get("workspace_id")
    try:
        if args.group == "member":
            from agent_platform.apps.cli.member_worker import member_work
            return member_work(project=project, api_url=args.api or cfg.get("api_url"), workspace_id=workspace,
                               profile=args.profile, as_json=args.json)
        if args.group == "status": result=client.call("GET", "/health")
        elif args.group == "accounts":
            from urllib.parse import quote
            if args.action == "list": result=client.call("GET", "/v1/accounts")
            elif args.action == "refresh": result=client.call("POST", "/v1/accounts/refresh", {"account_ref":args.account_ref})
            elif args.action == "refresh-status": result=client.call("GET", "/v1/accounts/refresh/"+quote(args.job_id,safe=""))
            else:
                if not workspace: raise RuntimeError("Select a workspace with 'workspace use <id>' or --workspace")
                path=client.scope(workspace)+"/accounts"
                if args.action == "workspace": result=client.call("GET",path)
                else: result=client.call("POST",path+"/"+quote(args.account_ref,safe="")+"/"+args.action)
        elif args.group == "notion":
            if not workspace: raise RuntimeError("Select a workspace with 'workspace use <id>' or --workspace")
            from urllib.parse import quote
            path=client.scope(workspace)+"/notion"
            if args.action == "status": result=client.call("GET",path)
            elif args.action == "configure": result=client.call("PUT",path,{"parent_page_id":args.parent_page_id})
            elif args.action == "initialize": result=client.call("POST",path+"/initialize",{"confirm_absent":args.confirm_absent})
            elif args.action.startswith("logs-"):
                logs=client.scope(workspace)+"/runs/"+quote(args.run_id,safe="")+"/notion/logs"
                if args.action == "logs-status": result=client.call("GET",logs)
                elif args.action == "logs-sync": result=client.call("POST",logs+"/sync")
                else:
                    if not 1<=len(args.reason)<=200:
                        raise RuntimeError("logs-confirm-absent requires a recovery reason of 1-200 characters")
                    result=client.call("POST",logs+"/confirm-absent",{"reason":args.reason})
            elif args.action.startswith("notes-"):
                notes=client.scope(workspace)+"/runs/"+quote(args.run_id,safe="")+"/notion/notes"
                if args.action == "notes-status": result=client.call("GET",notes)
                elif args.action == "notes-refresh": result=client.call("POST",notes+"/refresh")
                else:
                    if not 0<=args.after<=1_000_000_000 or not 1<=args.limit<=100:
                        raise RuntimeError("notes-history requires --after 0-1000000000 and --limit 1-100")
                    result=client.call("GET",notes+f"/history?after_revision={args.after}&limit={args.limit}")
            else: result=client.call("POST",path+"/sync",{"confirm_absent_run_id":args.confirm_absent_run})
        elif args.group == "workspace":
            if args.action == "list": result=client.call("GET", "/v1/workspaces")
            elif args.action == "create": result=client.call("POST", "/v1/workspaces", {"name":args.name,"slug":args.slug,"description":args.description})
            else:
                cfg["workspace_id"] = args.workspace_id; save_config(project,cfg); result={"workspace_id":args.workspace_id,"saved_to":str(config_path)}
        elif args.group == "experiment":
            if not workspace: raise RuntimeError("Select a workspace with 'workspace use <id>' or --workspace")
            # One faithful POST of the caller's own JSON object: the CLI declares no recipe,
            # workload module, metric or result schema of its own.
            body=read_json_file(args.file,"Experiment spec")
            result=client.call("POST",client.scope(workspace)+"/experiments",body)
        elif args.group == "resource":
            if not workspace: raise RuntimeError("Select a workspace with 'workspace use <id>' or --workspace")
            payload=read_json_file(args.file,f"{args.name} resource") if args.action=="set" else None
            current=client.call("GET",client.scope(workspace)+"/config")
            stored=current if isinstance(current,dict) else {}
            if args.action == "show":
                section=stored.get(args.name)
                result=section if isinstance(section,dict) else {}
            else:
                merged={key:(stored.get(key) if isinstance(stored.get(key),dict) else {}) for key in ("baseline","data","evaluation")}
                merged[args.name]=payload
                result=client.call("PUT",client.scope(workspace)+"/config",merged)
        elif args.group == "ask":
            if not workspace: raise RuntimeError("Select a workspace with 'workspace use <id>' or --workspace")
            if not 1<=args.max_minutes<=120 or not 0<=args.max_repair_attempts<=3:raise RuntimeError("Agent budget must be 1–120 minutes and 0–3 repairs")
            if args.max_repair_attempts and args.autonomy!="bounded_repairs":raise RuntimeError("Repairs require --autonomy bounded_repairs")
            payload={"text":args.text,"task_kind":args.type,"agent_profile":args.agent_profile}
            if args.agent_profile:
                payload.update({"runtime_kind":"cli","budget":{"max_minutes":args.max_minutes,"max_repair_attempts":args.max_repair_attempts},"autonomy":args.autonomy})
            result=client.call("POST", client.scope(workspace)+"/requests", payload,
                               headers={"Idempotency-Key":os.urandom(16).hex()})
        elif args.group=="requests":
            if not workspace:raise RuntimeError("Select a workspace with 'workspace use <id>' or --workspace")
            if not 1<=args.limit<=500:raise RuntimeError("Request list limit must be between 1 and 500")
            result=client.call("GET",client.scope(workspace)+f"/requests?limit={args.limit}")
        elif args.group=="request":
            if not workspace:raise RuntimeError("Select a workspace with 'workspace use <id>' or --workspace")
            from urllib.parse import quote, urlencode
            if args.action=="executions":
                if not 1<=args.limit<=100:raise RuntimeError("Execution report limit must be between 1 and 100")
                if args.reference_run_id is not None and not 1<=len(args.reference_run_id)<=120:raise RuntimeError("Reference run id must be 1 to 120 characters")
                if args.after is not None and not 1<=len(args.after)<=200:raise RuntimeError("Execution report cursor must be 1 to 200 characters")
                query={"limit":args.limit}
                if args.reference_run_id is not None:query["reference_run_id"]=args.reference_run_id
                if args.after is not None:query["after"]=args.after
                result=client.call("GET",client.scope(workspace)+"/requests/"+quote(args.request_id,safe="")+"/executions?"+urlencode(query))
            else:
                result=client.call("GET",client.scope(workspace)+"/requests/"+quote(args.request_id,safe=""))
        elif args.group == "runs":
            if not workspace: raise RuntimeError("Select a workspace with 'workspace use <id>' or --workspace")
            if not 0.5<=args.interval<=60:raise RuntimeError("Watch interval must be between 0.5 and 60 seconds")
            while True:
                result=client.call("GET", client.scope(workspace)+"/runs")
                emit(result,args.json)
                if not args.watch: break
                time.sleep(args.interval)
        elif args.group == "run":
            if not workspace: raise RuntimeError("Select a workspace with 'workspace use <id>' or --workspace")
            if args.action == "accept-proposal":
                if not args.idempotency_key or len(args.idempotency_key)>160:
                    raise RuntimeError("Proposal approval requires an explicit idempotency key of at most 160 characters")
                from urllib.parse import quote
                result=client.call("POST",client.scope(workspace)+"/requests/"+quote(args.request_id,safe="")+"/run",
                                   {"confirm":True},headers={"Idempotency-Key":args.idempotency_key})
            elif args.action == "start":
                if args.steps is not None and not 1<=args.steps<=10000:raise RuntimeError("Steps are outside supported bounds")
                if args.seed is not None and not 0<=args.seed<=2147483647:raise RuntimeError("Seed is outside supported bounds")
                payload={"provider":args.provider}
                if args.account_ref is not None:payload["account_ref"]=args.account_ref
                if args.steps is not None:payload["steps"]=args.steps
                if args.seed is not None:payload["seed"]=args.seed
                if args.preflight is not None:payload["preflight"]=args.preflight
                if args.task_subtype is not None:payload["task_subtype"]=args.task_subtype
                result=client.call("POST",client.scope(workspace)+"/experiments/"+args.experiment_id+"/runs",payload,headers={"Idempotency-Key":args.idempotency_key or os.urandom(16).hex()})
            elif args.action == "show": result=client.call("GET",client.scope(workspace)+"/runs/"+args.run_id)
            elif args.action=="resume":
                if not 1<=args.additional_steps<=10000:raise RuntimeError("Additional steps must be between 1 and 10000")
                result=client.call("POST",client.scope(workspace)+"/runs/"+args.run_id+"/resume",{"additional_steps":args.additional_steps},headers={"Idempotency-Key":args.idempotency_key or os.urandom(16).hex()})
            elif args.action=="diff":
                from difflib import unified_diff
                from urllib.parse import quote
                scope=client.scope(workspace);comparison=client.call("GET",scope+"/runs/"+args.older_run_id+"/compare/"+args.newer_run_id);before=client.call("GET",scope+"/runs/"+args.older_run_id+"/artifacts");after=client.call("GET",scope+"/runs/"+args.newer_run_id+"/artifacts")
                old_sources={a["relative_path"]:a for a in before if a["kind"] in {"source","source-module","config"} and (a["relative_path"]=="workload.py" or a["relative_path"].startswith("source/") or a["kind"]=="config")}
                new_sources={a["relative_path"]:a for a in after if a["kind"] in {"source","source-module","config"} and (a["relative_path"]=="workload.py" or a["relative_path"].startswith("source/") or a["kind"]=="config")}
                paths=sorted(set(old_sources)|set(new_sources));changes=[]
                for path in paths:
                    left=old_sources.get(path);right=new_sources.get(path)
                    old=(client.download(scope+f"/runs/{args.older_run_id}/artifacts/{quote(left['id'],safe='')}/content",limit=2_000_000).decode("utf-8",errors="replace").splitlines() if left else [])
                    new=(client.download(scope+f"/runs/{args.newer_run_id}/artifacts/{quote(right['id'],safe='')}/content",limit=2_000_000).decode("utf-8",errors="replace").splitlines() if right else [])
                    diff_text="\n".join(unified_diff(old,new,fromfile=args.older_run_id+"/"+path,tofile=args.newer_run_id+"/"+path,lineterm=""))
                    if diff_text:changes.append({"path":path,"diff":diff_text})
                result={"older_run_id":args.older_run_id,"newer_run_id":args.newer_run_id,"comparison":comparison,"files":changes}
            elif args.action == "cancel": result=client.call("POST",client.scope(workspace)+"/runs/"+args.run_id+"/cancel")
            elif args.action=="artifacts":result=client.call("GET",client.scope(workspace)+"/runs/"+args.run_id+"/artifacts")
            elif args.action=="comments":result=client.call("GET",client.scope(workspace)+"/runs/"+args.run_id+"/comments")
            elif args.action=="artifact":
                from urllib.parse import quote
                data=client.download(client.scope(workspace)+"/runs/"+args.run_id+"/artifacts/"+quote(args.artifact_id,safe="")+"/content")
                with args.output.open("xb") as output:output.write(data)
                result={"saved":str(args.output.resolve()),"bytes":len(data)}
            elif args.action in {"note","comment"}: result=client.call("POST",client.scope(workspace)+"/runs/"+args.run_id+("/notes" if args.action=="note" else "/comments"),{"body":args.text}); result={"saved":True}
            else:
                cursor=args.after;following=args.action=="follow" or getattr(args,"follow",False)
                if following and not 0.5<=args.interval<=60:raise RuntimeError("Log follow interval must be between 0.5 and 60 seconds")
                while True:
                    result=client.call("GET",client.scope(workspace)+"/runs/"+args.run_id+f"/logs?after={cursor}&limit=500")
                    emit(result,args.json); cursor=result.get("next_cursor",cursor)
                    if not following: break
                    time.sleep(args.interval)
        else: raise RuntimeError("Unsupported command")
        if not (args.group=="runs" and args.action=="list" or args.group=="run" and args.action in {"logs","follow"}):
            emit(result,args.json)
        return 0
    except KeyboardInterrupt: return 130
    except ApiError as exc:
        if args.json:print(json.dumps({"error":str(exc),"status":exc.status}),file=sys.stdout)
        else:print(str(exc), file=sys.stderr)
        return 4 if exc.status < 500 else 5
    except (OSError, RuntimeError, ValueError) as exc:
        if args.json:print(json.dumps({"error":str(exc),"exit_code":2}),file=sys.stdout)
        else:print(str(exc), file=sys.stderr)
        return 2

if __name__ == "__main__": raise SystemExit(main())
