import {useEffect, useRef, useState} from "react";
import {ApiError, request, Workspace, workspacePath} from "./api";
import "./notion-logs.css";

/** Cached log-mirror projection: exactly the fields the API allowlists, never a payload. */
export type NotionLogStatus = {
  run_id:string;state:"OFF"|"PENDING"|"RUNNING"|"SYNCED"|"WAITING_USER"|"ERROR";
  enabled:boolean;binding_version:number;log_binding_version:number|null;page_id:string|null;
  toggle_block_id:string|null;toggle_phase:string|null;acknowledged_through:number;pending:boolean;
  pending_first_sequence:number|null;pending_last_sequence:number|null;pending_phase:string|null;
  retained_from:number;retained_to:number;local_newer:boolean;
  error_category:string|null;required_action:string|null;updated_at:string|null;
};

const stateLabel:Record<NotionLogStatus["state"],string> = {
  OFF:"Off · no logs mirrored",PENDING:"Queued",RUNNING:"Syncing",SYNCED:"Synced",
  WAITING_USER:"Needs a person",ERROR:"Sync error",
};
const POLL_ACTIVE_MS=3000,POLL_IDLE_MS=10000,REASON_LIMIT=200;
const denied=(error:unknown) => error instanceof ApiError && [401,403,404].includes(error.status);
const readErrorText=(error:unknown) => error instanceof Error ? error.message : "Cached log status could not be read.";

/** Coarse age of the last recorded transition; never a promise about the next one. */
function age(value?:string|null) {
  if(!value)return "not recorded yet";
  const seen=new Date(value).getTime();
  if(Number.isNaN(seen))return "not recorded yet";
  const seconds=Math.max(0,Math.round((Date.now()-seen)/1000));
  if(seconds<60)return `${seconds}s ago`;
  if(seconds<3600)return `${Math.round(seconds/60)}m ago`;
  if(seconds<86400)return `${Math.round(seconds/3600)}h ago`;
  return `${Math.round(seconds/86400)}d ago`;
}

/** The one cached summary line the collapsed toggle shows. */
function summary(status:NotionLogStatus|null) {
  if(!status)return "Cached state for this run";
  const parts=[stateLabel[status.state],`acknowledged through #${status.acknowledged_through}`];
  if(status.retained_to)parts.push(`retained #${status.retained_from}-#${status.retained_to}`);
  if(status.local_newer)parts.push("local log is newer");
  if(status.state==="PENDING"||status.state==="RUNNING")
    parts.push(`batch #${status.pending_first_sequence}-#${status.pending_last_sequence}`);
  parts.push(`updated ${age(status.updated_at)}`);
  return parts.join(" · ");
}

type Outcome="ok"|"busy"|"denied"|"stale";

export function NotionLogMirrorPanel({workspaceId,runId,workspaceRole,canAdminIntegrations}:{
  workspaceId:string;runId:string;workspaceRole?:Workspace["role"];canAdminIntegrations?:boolean;
}) {
  const [status,setStatus]=useState<NotionLogStatus|null>(null);
  const [loading,setLoading]=useState(true);
  const [readError,setReadError]=useState("");
  const [accessDenied,setAccessDenied]=useState(false);
  const [reload,setReload]=useState(0);
  const [busy,setBusy]=useState<""|"sync"|"confirm">("");
  const [actionError,setActionError]=useState("");
  const [actionNotice,setActionNotice]=useState("");
  const [reason,setReason]=useState("");
  const [inspected,setInspected]=useState(false);
  const scopeRef=useRef("");           // the mounted workspace:run this component may still write state for
  const epochRef=useRef(0);            // generation within the mounted scope; only ever grows
  const tokenRef=useRef(0);
  // scope -> the one GET in flight for that scope. Keyed by scope and tagged with a
  // token, so a read held across a scope change can neither block the next scope's
  // read nor clean up after it: a held A must never block or leak into B.
  const inflightRef=useRef(new Map<string,{token:number;promise:Promise<Outcome>}>());
  const busyRef=useRef<""|"sync"|"confirm">("");
  const deniedRef=useRef(false);       // the poll loop reads this synchronously; state alone is a stale closure
  const activeRef=useRef(false);
  const readRef=useRef<(scope:string,epoch:number)=>Promise<Outcome>>(async()=>"stale");
  const endpoint=`${workspacePath(workspaceId)}/runs/${encodeURIComponent(runId)}/notion/logs`;
  // Both the workspace role and the server capability are required: a cached
  // role alone never authorises a shared-private integration write.
  const owner=workspaceRole==="owner"&&canAdminIntegrations===true;
  // A dispatched write may still be in flight, so its absence cannot be confirmed;
  // only a genuinely unresolved phase offers the recovery control, and which place
  // an owner must inspect depends on which phase is unresolved.
  const inFlight=Boolean(status&&(status.pending_phase==="SEND_INTENT"||status.toggle_phase==="SEND_INTENT"));
  const toggleUncertain=Boolean(status&&status.toggle_phase==="UNCERTAIN");
  const batchUncertain=Boolean(status&&status.pending_phase==="UNCERTAIN");
  const confirmable=toggleUncertain||batchUncertain;
  const batchLabel=status&&status.pending_first_sequence!==null
    ?`batch #${status.pending_first_sequence}-#${status.pending_last_sequence}`:"the pinned batch";

  activeRef.current=Boolean(status?.pending||status?.state==="PENDING"||status?.state==="RUNNING");

  /* The scope+generation fence, checked before every request and at every
     continuation, state write and cleanup. It is the only thing allowed to publish. */
  const current=(scope:string,epoch:number,token?:number) => {
    if(scopeRef.current!==scope||epochRef.current!==epoch)return false;
    return token===undefined||inflightRef.current.get(scope)?.token===token;
  };

  /* One cached read per scope. The fence is checked BEFORE the request is issued, so
     a superseded poll can never call the endpoint for a scope it no longer owns, and
     again after every await, so a response cannot reach a scope or generation it was
     not issued for. */
  async function read(scope:string,epoch:number):Promise<Outcome>{
    if(!scope||inflightRef.current.has(scope))return "busy";
    if(!current(scope,epoch))return "stale";
    const token=++tokenRef.current;
    setLoading(true);
    const attempt=(async():Promise<Outcome>=>{
      try{
        const next=await request<NotionLogStatus>(endpoint);
        if(!current(scope,epoch,token))return "stale";
        setStatus(next);setReadError("");setAccessDenied(false);deniedRef.current=false;
        return "ok";
      }catch(error){
        if(!current(scope,epoch,token))return "stale";
        if(denied(error)){
          deniedRef.current=true;setStatus(null);setAccessDenied(true);
          setReadError(error instanceof ApiError&&error.status===401
            ? "Sign in again to view this run's Notion logs."
            : "This run's Notion logs are unavailable to your current workspace membership.");
          return "denied";
        }
        setReadError(readErrorText(error));
        return "ok";
      }finally{
        if(inflightRef.current.get(scope)?.token===token)inflightRef.current.delete(scope);
        if(scopeRef.current===scope&&epochRef.current===epoch)setLoading(false);
      }
    })();
    inflightRef.current.set(scope,{token,promise:attempt});
    return attempt;
  }
  readRef.current=read;

  /* Exactly one authoritative read after a write: wait for a read already issued for
     this scope instead of stacking a second GET, then recheck the fence and start one
     fresh read (which is what sets loading again). */
  async function refresh(scope:string,epoch:number){
    const held=inflightRef.current.get(scope);
    if(held)await held.promise;
    if(!current(scope,epoch))return;
    await read(scope,epoch);
  }

  // A new workspace/run is a new scope: bump the generation, reset every scoped
  // field and start one bounded poll. Nothing from the previous scope survives, and
  // the growing generation is what rejects a write that started under the old one.
  useEffect(()=>{
    if(!workspaceId||!runId)return;
    const scope=`${workspaceId}:${runId}`;
    scopeRef.current=scope;
    epochRef.current+=1;
    setStatus(null);setLoading(true);setReadError("");setAccessDenied(false);
    setBusy("");setActionError("");setActionNotice("");setReason("");setInspected(false);
    busyRef.current="";deniedRef.current=false;
    let alive=true,timer=0;
    const schedule=()=>{
      if(alive&&!deniedRef.current&&document.visibilityState==="visible")
        timer=window.setTimeout(()=>void poll(),activeRef.current?POLL_ACTIVE_MS:POLL_IDLE_MS);
    };
    const poll=async()=>{
      if(!alive||deniedRef.current||document.visibilityState!=="visible")return;
      const outcome=await readRef.current(scope,epochRef.current);
      if(!alive||outcome==="denied"||outcome==="stale")return;
      schedule();
    };
    const onVisibility=()=>{
      // A hidden tab never restarts a loop the server already denied: only the
      // explicit Retry control clears that, and it does so with a new generation.
      if(document.visibilityState==="visible"&&!deniedRef.current){window.clearTimeout(timer);void poll();}
    };
    void poll();
    document.addEventListener("visibilitychange",onVisibility);
    return()=>{
      alive=false;window.clearTimeout(timer);
      if(scopeRef.current===scope)scopeRef.current="";
      document.removeEventListener("visibilitychange",onVisibility);
    };
  },[workspaceId,runId,endpoint,reload]);

  async function ownerAction(kind:"sync"|"confirm"){
    const scope=scopeRef.current;
    // Pin the scope and generation before anything is awaited or posted, and hold one
    // write at a time through the ref so a second click cannot post a second command.
    if(!owner||busyRef.current||!scope||scope!==`${workspaceId}:${runId}`)return;
    const epoch=epochRef.current+1;
    const held=status;
    // Invalidate the pre-write generation BEFORE the POST: a read already in flight
    // for the old state can no longer publish, clear loading or overwrite the result.
    epochRef.current=epoch;
    busyRef.current=kind;setBusy(kind);setActionError("");
    if(kind==="sync"){
      setActionNotice("Queueing this run's Notion log sync…");
      if(held)setStatus({...held,state:"PENDING",pending:true});
    }else setActionNotice("Recording your confirmation…");
    try{
      const result=await request<NotionLogStatus&{job_id?:string|null}>(
        kind==="sync"?`${endpoint}/sync`:`${endpoint}/confirm-absent`,
        kind==="sync"?{method:"POST"}:{method:"POST",body:JSON.stringify({reason:reason.trim()})});
      if(!current(scope,epoch))return;
      setStatus(result);
      if(kind==="sync")setActionNotice(result.job_id
        ? `Log sync queued as ${result.job_id} (state ${result.state}). The lane runs it next; this panel reads cached state only.`
        : "Log sync was accepted.");
      else{
        setActionNotice(result.job_id
          ? `Confirmation recorded. The same pinned batch is now queued for one new attempt as ${result.job_id} (state ${result.state}).`
          : "Confirmation recorded. The same pinned batch is queued for one new attempt.");
        setReason("");setInspected(false);
      }
      await refresh(scope,epoch);
    }catch(error){
      if(!current(scope,epoch))return;
      if(denied(error))deniedRef.current=true;
      setStatus(held);
      setActionError(denied(error)
        ? "Your workspace role cannot change this run's Notion log mirror."
        : readErrorText(error));
      await refresh(scope,epoch);
    }finally{
      if(current(scope,epoch)){
        busyRef.current="";setBusy("");
        setActionNotice(value=>value.endsWith("…")?"":value);
      }
    }
  }

  const retryRead=()=>{deniedRef.current=false;setAccessDenied(false);setReadError("");setLoading(true);setReload(value=>value+1);};

  return <details className="notion-logs">
    <summary>Notion logs<small>{summary(status)}</small></summary>
    <div className="notion-logs-body" aria-busy={loading||busy!==""}>
      <p className="notion-note">Redacted run-log deltas mirrored under one collapsed toggle on this run's Notion page. This panel reads the cached local record only: it does not contact Notion.</p>
      {loading&&!status&&!accessDenied&&<p className="notion-message" role="status">Loading cached log status…</p>}
      {accessDenied&&<div className="alert error" role="alert">
        <strong>Notion log status unavailable</strong>
        <span>{readError}</span>
        <button className="button mini subtle" onClick={retryRead}>Retry read</button>
      </div>}
      {!accessDenied&&readError&&<div className="alert error" role="alert">
        <strong>Cached log status could not be read</strong>
        <span>{readError}{status?" Showing the last cached status.":""}</span>
        <button className="button mini subtle" onClick={retryRead}>Retry read</button>
      </div>}
      {status&&!accessDenied&&<>
        <div className="notion-status-grid">
          <div><span>Log mirror</span><strong>{stateLabel[status.state]}</strong>
            {status.enabled&&status.binding_version!==status.log_binding_version&&
              <span className="notion-state notion-state-stale_binding">older binding</span>}</div>
          <div><span>Acknowledged cursor</span><strong>#{status.acknowledged_through}
            {status.retained_to?` of #${status.retained_from}-#${status.retained_to}`:" · no retained records"}</strong></div>
          <div><span>Pending batch</span><strong>{status.pending&&status.pending_first_sequence!==null
            ?`#${status.pending_first_sequence}-#${status.pending_last_sequence} · ${status.pending_phase||status.toggle_phase||"queued"}`
            :"none pinned"}</strong></div>
          <div><span>Cached freshness</span><strong>{age(status.updated_at)}</strong></div>
        </div>
        {!status.enabled&&<p className="notion-message">The Notion run mirror is off for this workspace, so no log delta is queued. An owner can bind and initialize it above.</p>}
        {status.enabled&&status.state==="OFF"&&<p className="notion-message">This run has no log-mirror record in the current binding yet. Mirror this run's page first, then sync its logs.</p>}
        {status.local_newer&&status.state!=="WAITING_USER"&&status.state!=="ERROR"&&
          <p className="notion-message" role="status">Local log output is newer than the acknowledged cursor{status.pending?" and a batch is already queued.":"."}</p>}
        {status.state==="SYNCED"&&!status.local_newer&&<p className="notion-message">Every retained log record is acknowledged. New output appears here as it is queued.</p>}
        {(status.state==="PENDING"||status.state==="RUNNING")&&
          <p className="notion-message" role="status">A durable local attempt is {status.state==="RUNNING"?"running":"queued"}. This panel shows cached state and never waits on Notion.</p>}
        {status.state==="WAITING_USER"&&<p className="notion-message" role="status">{status.required_action||"The last log sync stopped and needs an owner decision."}</p>}
        {status.state==="ERROR"&&<p className="notion-message" role="alert">{status.required_action||"The last log sync failed. Local logs are unchanged; resolve the cause and sync again."}</p>}
        {status.error_category&&<p className="notion-note">Reported category: {status.error_category}</p>}
        {owner?<div className="notion-owner-controls">
          <div className="notion-actions">
            <button className="button mini primary" disabled={busy!==""||!status.enabled}
              aria-busy={busy==="sync"} onClick={()=>void ownerAction("sync")}>
              {busy==="sync"?"Queueing…":"Sync this run's logs"}</button>
          </div>
          <small>Owner only. One bounded batch is queued for the selected run; Notion errors never block the run itself.</small>
          {confirmable&&!inFlight?<div className="notion-logs-confirm">
            <p className="notion-message">No retry happens without your confirmation: the lane will not re-send this batch on its own. Confirm only after checking Notion yourself — {toggleUncertain&&batchUncertain
              ?`open this run's page and check that no logs section for this run was created, then check that ${batchLabel} is absent from the section that is there`
              :toggleUncertain
                ?"open this run's page and check that no logs section (collapsed toggle) for this run was created"
                :`open this run's existing logs section and check that ${batchLabel} is not present`}.</p>
            <label className="notion-confirm"><input type="checkbox" checked={inspected}
              onChange={event=>setInspected(event.target.checked)}/>I checked that place in Notion and this batch is not there.</label>
            <label className="notion-parent-field">Reason recorded with the reset
              <input aria-label="Recovery reason" value={reason} maxLength={REASON_LIMIT} autoComplete="off"
                onChange={event=>setReason(event.target.value)} placeholder="e.g. opened the page, no logs section present"/></label>
            <div className="notion-actions">
              <button className="button mini subtle" disabled={busy!==""||!inspected||!reason.trim()}
                aria-busy={busy==="confirm"} onClick={()=>void ownerAction("confirm")}>
                {busy==="confirm"?"Recording…":"Confirm batch absent"}</button>
            </div>
            <small>Confirming queues one new durable attempt that reuses the same pinned batch. Local log records are never rewritten.</small>
          </div>:inFlight
            ?<p className="notion-note">A write for this run may still be in flight, so confirming an absence is refused until the lane settles it. This panel keeps reading cached state.</p>
            :<p className="notion-note">Confirming an absent batch is offered only while an append is genuinely unresolved.</p>}
        </div>:<p className="notion-note">Only workspace owners with the integration capability can queue or confirm a log sync. Cached log state stays visible to your membership.</p>}
      </>}
      {actionError&&<div className="alert error" role="alert"><span>{actionError}</span></div>}
      {actionNotice&&<p className="notion-notice" role="status">{actionNotice}</p>}
    </div>
  </details>;
}
