import {FormEvent, useEffect, useMemo, useRef, useState} from "react";
import {ApiError, request, TrackingHistoryPage, TrackingRefreshJob, TrackingSnapshot, Workspace, workspacePath} from "./api";

const PAGE_SIZE = 200;
const MAX_NEWER_CURSORS = 64;
const SUMMARY_RENDER_LIMIT = 32;
const ARTIFACT_RENDER_LIMIT = 20;

const when = (value?:string|null) => value ? new Date(value).toLocaleString([], {dateStyle:"medium",timeStyle:"short"}) : "Not recorded";
const age = (value?:string|null) => {
  if(!value)return "age unknown";
  const stamp=Date.parse(value),seconds=Math.floor((Date.now()-stamp)/1000);
  if(!Number.isFinite(stamp)||seconds<0)return "age unknown";
  if(seconds<60)return "under a minute ago";
  if(seconds<3600)return `${Math.floor(seconds/60)} minutes ago`;
  if(seconds<86400)return `${Math.floor(seconds/3600)} hours ago`;
  return `${Math.floor(seconds/86400)} days ago`;
};
const statusLabel = (status?:TrackingSnapshot["status"]) => ({
  UNBOUND:"Not linked",IDLE:"No read yet",QUEUED:"Queued",RUNNING:"Reading",
  READY:"Cached",ERROR:"Refresh error",
}[status||"UNBOUND"]);
const readinessLabel = (status?:TrackingSnapshot["reader_readiness"]) => ({
  DISABLED:"Reader disabled on coordinator",
  CREDENTIALS_MISSING:"Coordinator credential is missing",
  SDK_MISSING:"Pinned W&B SDK is not installed",
  SDK_VERSION_MISMATCH:"Installed W&B SDK version does not match the pin",
  READY:"Reader configured; W&B connection is not confirmed until a read succeeds",
}[status||"DISABLED"]);
const errorLabel = (category?:string|null) => ({
  CONFIGURED_UNAVAILABLE:"Reader is disabled or not configured",
  DEPENDENCY_MISSING:"Pinned W&B SDK is unavailable",
  TIMEOUT:"W&B read exceeded its time limit",
  REMOTE_AUTH:"W&B rejected the configured credential",
  RATE_LIMITED:"W&B rate limit reached",
  INVALID_RESPONSE:"W&B returned unsupported metadata",
  REMOTE_UNAVAILABLE:"W&B could not be reached",
  BUDGET_EXHAUSTED:"Refresh reached its bounded read budget",
  INTERRUPTED:"Refresh stopped before completion",
}[category||""]||"Refresh failed");
const deniedStatus = (error:unknown) => error instanceof ApiError && [401,403,404].includes(error.status);
const httpStatus = (error:unknown) => error instanceof ApiError ? error.status : undefined;
const errorMessage = (error:unknown) => error instanceof Error ? error.message : "The cached W&B view could not be loaded.";

type CachedPage = {metricKey:string;cursor:number|null;page:TrackingHistoryPage};
type BindingResult = {entity:string;project:string;remote_run_id:string};

export function WandbTrackingPanel({workspaceId,runId,workspaceRole,canAdminIntegrations,preferredMetric,isEtc}:{
  workspaceId:string;runId:string;workspaceRole?:Workspace["role"];canAdminIntegrations?:boolean;preferredMetric?:string|null;isEtc:boolean;
}) {
  const [snapshot,setSnapshot]=useState<TrackingSnapshot|null>(null);
  const [loadError,setLoadError]=useState("");
  const [accessDenied,setAccessDenied]=useState(false);
  const [loading,setLoading]=useState(true);
  const [reload,setReload]=useState(0);
  const snapshotGeneration=useRef(0);
  const [metricKey,setMetricKey]=useState("");
  const [pageCursor,setPageCursor]=useState<number|null>(null);
  const [newerCursors,setNewerCursors]=useState<Array<number|null>>([]);
  const [pageState,setPageState]=useState<CachedPage|null>(null);
  const [pageLoading,setPageLoading]=useState(false);
  const [pageError,setPageError]=useState("");
  const [pageReload,setPageReload]=useState(0);
  const pageGeneration=useRef(0);
  const lastSuccess=useRef<string|null>(null);
  const [entity,setEntity]=useState("");
  const [project,setProject]=useState("");
  const [remoteRunId,setRemoteRunId]=useState("");
  const [actionBusy,setActionBusy]=useState(false);
  const [actionError,setActionError]=useState("");
  const [actionNotice,setActionNotice]=useState("");
  const [acceptedJob,setAcceptedJob]=useState<TrackingRefreshJob|null>(null);
  const endpoint=`${workspacePath(workspaceId)}/runs/${encodeURIComponent(runId)}/tracking`;
  // Server capability wins: a workspace owner who is not the coordinator cannot bind shared credentials.
  const owner=canAdminIntegrations??(workspaceRole==="owner");

  useEffect(()=>{
    if(!workspaceId||!runId)return;
    let alive=true,polling=false;
    const generation=++snapshotGeneration.current;
    const poll=async()=>{
      if(document.visibilityState!=="visible"||polling||accessDenied)return;
      polling=true;
      if(!snapshot)setLoading(true);
      try{
        const result=await request<TrackingSnapshot>(endpoint);
        // A coordinator that answers without one of the three list projections is read as empty
        // lists rather than as a crash: an absent field is missing data, and the panel states
        // everything else it did read instead of blanking the whole workbench.
        if(alive&&snapshotGeneration.current===generation){
          setSnapshot({...result,summary:result.summary||[],history:result.history||[],artifacts:result.artifacts||[]});
          setLoadError("");setAccessDenied(false);
        }
      }catch(error){
        if(alive&&snapshotGeneration.current===generation){
          if(deniedStatus(error)){
            setSnapshot(null);setAccessDenied(true);
            setLoadError(httpStatus(error)===401?"Sign in again to view this run.":"This run is unavailable to your current workspace membership.");
          }else if(httpStatus(error)!==undefined&&(httpStatus(error)||0)<500){
            setSnapshot(null);setLoadError(errorMessage(error));
          }else{
            setLoadError(errorMessage(error));
          }
        }
      }finally{
        polling=false;
        if(alive&&snapshotGeneration.current===generation)setLoading(false);
      }
    };
    void poll();
    const interval=snapshot?.status==="QUEUED"||snapshot?.status==="RUNNING"?3000:10000;
    const timer=window.setInterval(()=>void poll(),interval);
    return()=>{alive=false;snapshotGeneration.current++;window.clearInterval(timer);};
  },[workspaceId,runId,endpoint,reload,snapshot?.status,accessDenied]);

  const metricKeys=useMemo(()=>{
    if(!snapshot)return [] as string[];
    const all=[...new Set([...(snapshot.history_metric_keys||[]),...snapshot.history.map(item=>item.key)])].sort((a,b)=>a.localeCompare(b));
    const visible=all.slice(0,100);
    if(preferredMetric&&all.includes(preferredMetric)&&!visible.includes(preferredMetric))visible[visible.length-1]=preferredMetric;
    return [...new Set(visible)].sort((a,b)=>a.localeCompare(b));
  },[snapshot,preferredMetric]);
  const metricSignature=metricKeys.join("\u0000");

  useEffect(()=>{
    if(!metricKeys.length){setMetricKey("");return;}
    if(!metricKeys.includes(metricKey))setMetricKey(preferredMetric&&metricKeys.includes(preferredMetric)?preferredMetric:metricKeys[0]);
  },[metricSignature,metricKey,preferredMetric]);

  useEffect(()=>{
    if(snapshot?.last_success_at&&snapshot.last_success_at!==lastSuccess.current){
      lastSuccess.current=snapshot.last_success_at;
      setPageCursor(null);setNewerCursors([]);
    }
  },[snapshot?.last_success_at]);

  useEffect(()=>{
    if(!metricKey||!snapshot?.binding||accessDenied){setPageState(null);setPageError("");return;}
    let alive=true;
    const generation=++pageGeneration.current;
    setPageLoading(true);setPageError("");
    const params=new URLSearchParams({metric_key:metricKey,limit:String(PAGE_SIZE)});
    if(pageCursor!==null)params.set("before_step",String(pageCursor));
    request<TrackingHistoryPage>(`${endpoint}/history?${params.toString()}`).then(page=>{
      if(page.items.length>500)throw new Error("The server returned an oversized history page.");
      if(alive&&pageGeneration.current===generation)setPageState({metricKey,cursor:pageCursor,page});
    }).catch(error=>{
      if(!alive||pageGeneration.current!==generation)return;
      if(deniedStatus(error)){
        setSnapshot(null);setAccessDenied(true);
        setLoadError(httpStatus(error)===401?"Sign in again to view this run.":"This run is unavailable to your current workspace membership.");
      }else if(httpStatus(error)!==undefined&&(httpStatus(error)||0)<500){
        setPageState(null);setPageError(errorMessage(error));
      }else{
        setPageError(errorMessage(error));
      }
    }).finally(()=>{if(alive&&pageGeneration.current===generation)setPageLoading(false);});
    return()=>{alive=false;pageGeneration.current++;};
  },[workspaceId,runId,endpoint,metricKey,pageCursor,snapshot?.last_success_at,accessDenied,pageReload]);

  const visiblePage=pageState?.metricKey===metricKey&&pageState.cursor===pageCursor?pageState.page:null;
  const pageItems=(visiblePage?.items||[]).filter(item=>Number.isFinite(item.step)&&Number.isFinite(item.value));
  const values=pageItems.map(item=>item.value);
  const minValue=values.length?Math.min(...values):0,maxValue=values.length?Math.max(...values):0;
  const valueSpan=maxValue-minValue||1;
  const chartPoints=pageItems.map((item,index)=>{
    const x=pageItems.length===1?160:index*320/(pageItems.length-1);
    const y=62-((item.value-minValue)/valueSpan)*50;
    return `${x.toFixed(2)},${y.toFixed(2)}`;
  }).join(" ");
  const shownSummary=(snapshot?.summary||[]).slice(0,SUMMARY_RENDER_LIMIT);
  const shownArtifacts=(snapshot?.artifacts||[]).slice(0,ARTIFACT_RENDER_LIMIT);
  const inFlight=snapshot?.status==="QUEUED"||snapshot?.status==="RUNNING";
  const stale=snapshot?.status==="ERROR"&&Boolean(snapshot.last_success_at);

  function retrySnapshot(){setAccessDenied(false);setLoadError("");setReload(value=>value+1);}
  function chooseMetric(value:string){setMetricKey(value);setPageCursor(null);setNewerCursors([]);setPageState(null);setPageError("");}
  function olderPage(){
    if(!visiblePage?.has_more||visiblePage.next_before_step===null||visiblePage.next_before_step===undefined)return;
    setNewerCursors(current=>[...current,pageCursor].slice(-MAX_NEWER_CURSORS));
    setPageCursor(visiblePage.next_before_step);
  }
  function newerPage(){
    if(!newerCursors.length)return;
    const previous=newerCursors[newerCursors.length-1];
    setNewerCursors(current=>current.slice(0,-1));
    setPageCursor(previous);
  }

  async function bindRun(event:FormEvent){
    event.preventDefault();if(actionBusy||!owner)return;
    setActionBusy(true);setActionError("");setActionNotice("");
    try{
      await request<BindingResult>(`${endpoint}/binding`,{method:"POST",body:JSON.stringify({entity:entity.trim(),project:project.trim(),remote_run_id:remoteRunId.trim()})});
      setActionNotice("W&B reference linked. It cannot be changed after linking.");
      setSnapshot(null);
      setEntity("");setProject("");setRemoteRunId("");setReload(value=>value+1);
    }catch(error){
      if(deniedStatus(error)){setSnapshot(null);setAccessDenied(true);setLoadError("This run is unavailable to your current workspace membership.");}
      else setActionError(errorMessage(error));
    }finally{setActionBusy(false);}
  }

  async function refreshTracking(){
    if(actionBusy||!owner||!snapshot?.binding||snapshot.reader_readiness!=="READY"||inFlight)return;
    setActionBusy(true);setActionError("");setActionNotice("");
    try{
      const job=await request<TrackingRefreshJob>(`${endpoint}/refresh`,{method:"POST"});
      setAcceptedJob(job);setActionNotice(`Refresh job ${job.job_id} ${job.reused?"is already":"was"} ${job.status}.`);
      setSnapshot(current=>current?{...current,status:job.status==="running"?"RUNNING":"QUEUED"}:current);
      setReload(value=>value+1);
    }catch(error){
      if(deniedStatus(error)){setSnapshot(null);setAccessDenied(true);setLoadError("This run is unavailable to your current workspace membership.");}
      else setActionError(errorMessage(error));
    }finally{setActionBusy(false);}
  }

  return <section className="tracking-panel" aria-labelledby={`tracking-title-${runId}`}>
    <div className="tracking-panel-head">
      <div><h3 id={`tracking-title-${runId}`}>{isEtc?"ETC W&B observations":"W&B telemetry"}</h3>
        <p className="muted">Cached remote observations only. They do not change this run’s local result or evaluation.</p></div>
      {snapshot&&<span className={`pill ${snapshot.status==="ERROR"?"failed":snapshot.status==="READY"?"local":"waiting"}`} role="status">{statusLabel(snapshot.status)}</span>}
    </div>
    {loading&&!snapshot&&!accessDenied&&<div className="tracking-message" role="status">Loading cached W&B status…</div>}
    {loadError&&<div className="alert error" role="alert"><strong>{accessDenied?"Run access unavailable":"Cached W&B status could not be refreshed"}</strong><span>{loadError}{snapshot?" Showing the last retrieved snapshot.":""}</span><button className="button mini subtle" onClick={retrySnapshot}>Retry</button></div>}
    {accessDenied&&!snapshot&&<div className="tracking-message">No cached telemetry or owner actions are shown for this selection.</div>}
    {snapshot&&!accessDenied&&<>
      <div className="tracking-status-line"><span>Coordinator reader</span><strong>{readinessLabel(snapshot.reader_readiness)}</strong></div>
      {snapshot.binding?<>
        <div className="tracking-status-line"><span>Linked W&B run</span><code>{snapshot.binding.entity}/{snapshot.binding.project}/{snapshot.binding.remote_run_id}</code></div>
        <div className="tracking-status-line"><span>Last attempt</span><strong>{when(snapshot.last_attempt_at)}</strong></div>
        <div className="tracking-status-line"><span>Last successful read</span><strong>{when(snapshot.last_success_at)} · {age(snapshot.last_success_at)}</strong></div>
        {snapshot.status==="ERROR"&&<div className={`alert ${stale?"warning":"error"}`} role="status"><strong>{errorLabel(snapshot.error_category)}</strong><span>{stale?"Showing the last successful cached values.":"No successful W&B read is cached yet."}</span></div>}
        {owner&&<div className="tracking-actions">
          <button className="button subtle" onClick={()=>void refreshTracking()} disabled={actionBusy||inFlight||snapshot.reader_readiness!=="READY"} aria-busy={actionBusy||inFlight}>
            {inFlight?(snapshot.status==="QUEUED"?"Refresh queued…":"Reading W&B…"):actionBusy?"Submitting refresh…":"Refresh cached telemetry"}
          </button>
          {!inFlight&&snapshot.reader_readiness!=="READY"&&<small>{readinessLabel(snapshot.reader_readiness)}. Set up the coordinator, then restart it.</small>}
        </div>}
        {acceptedJob&&<p className="tracking-message" role="status">Refresh job <code>{acceptedJob.job_id}</code> accepted ({acceptedJob.status}{acceptedJob.reused?", existing job":""}). Cached values remain visible while it runs.</p>}
        {actionNotice&&<p className="tracking-message" role="status">{actionNotice}</p>}
        {actionError&&<div className="alert error" role="alert"><span>{actionError}</span></div>}
        <div className="tracking-subsection">
          <div className="tracking-subhead"><h4>Summary scalars</h4><span>{snapshot.summary.length} cached</span></div>
          {shownSummary.length?<div className="tracking-summary">{shownSummary.map(item=><div className="tracking-value" key={item.key}><span>{item.key}</span><strong>{Number.isFinite(item.value)?item.value.toPrecision(6):"Unavailable"}</strong></div>)}</div>:<p className="tracking-message">No summary scalars are cached.</p>}
          {(snapshot.summary.length>SUMMARY_RENDER_LIMIT||snapshot.summary_truncated)&&<p className="tracking-note">Panel preview shows at most {SUMMARY_RENDER_LIMIT} values. {snapshot.summary_truncated?"The cache summary projection also has additional values beyond its 1,000-row limit.":"More cached summary values are omitted from this panel."}</p>}
        </div>
        <div className="tracking-subsection">
          <div className="tracking-subhead"><h4>Metric history</h4>{metricKeys.length>0&&<label className="tracking-selector">Metric<select aria-label="W&B history metric" value={metricKey} onChange={event=>chooseMetric(event.target.value)}>{metricKeys.map(key=><option key={key} value={key}>{key}</option>)}</select></label>}</div>
          {snapshot.history_metric_keys_truncated&&<p className="tracking-note">The metric selector is showing a bounded list of cached names; some metric names may be omitted.</p>}
          {!metricKeys.length?<p className="tracking-message">No W&B metric history is cached for this run.</p>:<>
            <div className="tracking-page-controls"><button className="button mini subtle" onClick={newerPage} disabled={!newerCursors.length||pageLoading}>Newer page</button>
              <span>{pageItems.length?`Steps ${pageItems[0].step}–${pageItems[pageItems.length-1].step}`:"No points on this page"}</span>
              <button className="button mini subtle" onClick={olderPage} disabled={!visiblePage?.has_more||pageLoading}>Older cached points</button></div>
            {pageLoading&&!visiblePage&&<div className="tracking-message" role="status">Loading cached points…</div>}
            {pageError&&<div className="alert error" role="alert"><span>{pageError}{visiblePage?" Showing the current cached page.":""}</span><button className="button mini subtle" onClick={()=>setPageReload(value=>value+1)}>Retry page</button></div>}
            {visiblePage&&pageItems.length>0&&<figure className="tracking-chart"><svg viewBox="0 0 320 76" role="img" aria-label={`${metricKey} values from cached W&B history`}>
              <line x1="0" y1="63" x2="320" y2="63" stroke="var(--line)" strokeWidth="1"/>
              {pageItems.length===1?<circle cx="160" cy={chartPoints.split(",")[1]} r="3.5" fill="var(--mint)"/>:<polyline points={chartPoints} fill="none" stroke="var(--mint)" strokeWidth="2" strokeLinejoin="round" strokeLinecap="round"/>}
            </svg><figcaption>{pageItems.length} cached points · step range {pageItems[0].step}–{pageItems[pageItems.length-1].step}</figcaption></figure>}
            {visiblePage&&pageItems.length===0&&<p className="tracking-message">No finite points are available on this cached page.</p>}
            {visiblePage?.has_more&&<p className="tracking-note">Older points for this metric are already in the local cache.</p>}
          </>}
          {snapshot.history_truncated&&<p className="tracking-note">The general snapshot preview is clipped to its newest 500 rows. Metric pages above read the remaining locally cached points without contacting W&B.</p>}
          {snapshot.history_complete===false&&<p className="tracking-note">Remote history traversal is incomplete. An owner can continue it with an explicit refresh when the reader is configured.</p>}
          {acceptedJob&&(snapshot.status==="QUEUED"||snapshot.status==="RUNNING")&&<p className="tracking-note">Remote history may gain more points after this refresh completes.</p>}
        </div>
        <div className="tracking-subsection">
          <div className="tracking-subhead"><h4>Artifact metadata</h4><span>{snapshot.artifacts.length} cached</span></div>
          {shownArtifacts.length?<div className="tracking-artifacts">{shownArtifacts.map(item=><div className="tracking-artifact" key={item.remote_artifact_id}>
            <strong>{item.name||item.remote_artifact_id}</strong><span>{item.artifact_type||"Artifact"}{item.version?` · ${item.version}`:""}{item.state?` · ${item.state}`:""}</span>
            <small>{item.created_at?when(item.created_at):"Creation time unknown"}{item.size_bytes===null?"":` · ${(item.size_bytes/1024).toFixed(1)} KB`}{item.digest?` · ${item.digest.slice(0,12)}`:""}</small>
          </div>)}</div>:<p className="tracking-message">No artifact metadata is cached.</p>}
          {(snapshot.artifacts.length>ARTIFACT_RENDER_LIMIT||snapshot.artifacts_truncated)&&<p className="tracking-note">Panel preview shows at most {ARTIFACT_RENDER_LIMIT} artifact records. {snapshot.artifacts_truncated?"The cache projection also has additional records beyond its 100-row limit.":"More cached artifact metadata is omitted from this panel."}</p>}
          {snapshot.artifact_has_more&&<p className="tracking-note">W&B reports another remote artifact page; it has not yet been synchronized.</p>}
        </div>
      </>:<>
        <p className="tracking-message">W&B is not linked to this local run. Linking is immutable; check the entity, project and run ID carefully.</p>
        {owner?<form className="tracking-bind-form" onSubmit={event=>void bindRun(event)}>
          <label>Entity<input value={entity} maxLength={128} onChange={event=>setEntity(event.target.value)} required autoComplete="off"/></label>
          <label>Project<input value={project} maxLength={128} onChange={event=>setProject(event.target.value)} required autoComplete="off"/></label>
          <label>W&B run ID<input value={remoteRunId} maxLength={128} onChange={event=>setRemoteRunId(event.target.value)} required autoComplete="off"/></label>
          <button className="button subtle" disabled={actionBusy||!entity.trim()||!project.trim()||!remoteRunId.trim()}>{actionBusy?"Linking…":"Link W&B run"}</button>
        </form>:<p className="tracking-note">Only a workspace owner can link a W&B run or refresh its cache.</p>}
        {actionError&&<div className="alert error" role="alert"><span>{actionError}</span></div>}
      </>}
    </>}
  </section>;
}
