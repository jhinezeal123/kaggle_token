import {useEffect, useRef, useState} from "react";
import {request, WorkspaceHealth, workspacePath} from "./api";

const when = (value?:string|null) => value ? new Date(value).toLocaleString([], {dateStyle:"medium",timeStyle:"short"}) : "No observation recorded";
const age = (value?:string|null) => {
  if(!value)return "Age unknown";
  const stamp=Date.parse(value);
  if(!Number.isFinite(stamp))return "Age unknown";
  const seconds=Math.floor((Date.now()-stamp)/1000);
  if(seconds<0)return "Clock difference unknown";
  if(seconds<60)return "under a minute ago";
  if(seconds<3600)return `${Math.floor(seconds/60)} minutes ago`;
  if(seconds<86400)return `${Math.floor(seconds/3600)} hours ago`;
  return `${Math.floor(seconds/86400)} days ago`;
};
const statusClass = (status:string) => status === "healthy" ? "local" : status === "degraded" ? "failed" : status === "unavailable" ? "unavailable" : "waiting";
const statusLabel = (status:string) => ({healthy:"Healthy",degraded:"Degraded",stale:"Stale",unknown:"Unknown",unavailable:"Unavailable"}[status] || "Unknown");

export function WorkspaceHealthPanel({workspaceId,onOpenConnections,onOpenRuns}:{
  workspaceId:string;onOpenConnections:()=>void;onOpenRuns:()=>void;
}) {
  const [snapshot,setSnapshot]=useState<WorkspaceHealth|null>(null);
  const [error,setError]=useState("");
  const [loading,setLoading]=useState(false);
  const [reload,setReload]=useState(0);
  const generation=useRef(0);
  const visible=snapshot?.workspace_id===workspaceId?snapshot:null;

  useEffect(()=>{
    if(!workspaceId)return;
    let alive=true,polling=false;
    const requestGeneration=++generation.current;
    setError("");
    const poll=async()=>{
      if(document.visibilityState!=="visible"||polling)return;
      polling=true;setLoading(true);
      try{
        const result=await request<WorkspaceHealth>(`${workspacePath(workspaceId)}/health`);
        if(alive&&generation.current===requestGeneration)setSnapshot(result);
      }catch(reason){
        if(alive&&generation.current===requestGeneration)setError((reason as Error).message);
      }finally{
        polling=false;
        if(alive&&generation.current===requestGeneration)setLoading(false);
      }
    };
    void poll();
    const timer=window.setInterval(()=>void poll(),10000);
    return()=>{alive=false;generation.current++;window.clearInterval(timer);};
  },[workspaceId,reload]);

  const coordinator=visible?.coordinator;
  const jobs=visible?.jobs;
  const accounts=visible?.accounts;
  const refreshJobs=accounts?.refresh_jobs;
  const observedRange=accounts?.observed_snapshot_count
    ? accounts.oldest_observed_at===accounts.newest_observed_at
      ? `${when(accounts.newest_observed_at)} (${age(accounts.newest_observed_at)})`
      : `${when(accounts.oldest_observed_at)} to ${when(accounts.newest_observed_at)} (${accounts.observed_snapshot_count} of ${accounts.account_count} snapshots observed)`
    : "No cached observation timestamp";
  const coordinatorLabel=coordinator?.running?statusLabel(coordinator.status):"Stopped";

  return <section className="panel health-panel" aria-labelledby="health-title">
    <div className="panel-head">
      <div><div className="eyebrow">LOCAL OPERATIONS</div><h2 id="health-title">Health and freshness</h2></div>
      <div className="health-actions">
        {coordinator&&<span className={`pill ${statusClass(coordinator.status)}`} role="status">Coordinator {coordinatorLabel}</span>}
        <button className="button subtle" onClick={()=>setReload(value=>value+1)} disabled={loading} aria-busy={loading}>
          {loading&&!visible?"Checking…":"Refresh health"}
        </button>
      </div>
    </div>
    <p className="intro">Read-only status for this workspace, the local coordinator, and cached account observations. It does not refresh accounts or start jobs.</p>
    {error&&<div className="alert error" role="alert"><strong>Health snapshot could not be refreshed</strong><span>{error}{visible?" Showing the last successful snapshot.":" Retry when the coordinator is available."}</span></div>}
    {!visible&&loading&&<div className="empty-state" role="status">Checking coordinator, workspace queue, and cached account status…</div>}
    {!visible&&!loading&&!error&&<div className="empty-state">No health snapshot is available yet.</div>}
    {visible&&<>
      <div className="health-columns">
        <div className="health-block">
          <div className="health-block-head"><h3>Coordinator</h3><span className={`pill ${statusClass(coordinator!.status)}`}>{coordinatorLabel}</span></div>
          <div className="setting-line"><span>Scheduler thread</span><strong>{coordinator!.running?"Running":"Stopped"}</strong></div>
          <div className="setting-line"><span>Last successful tick</span><strong>{coordinator!.last_successful_tick_at?when(coordinator!.last_successful_tick_at):"No successful tick recorded"}</strong></div>
          {coordinator!.last_failure_at&&<div className="setting-line"><span>Last safe failure</span><strong>{coordinator!.last_failure_category||"Unknown failure"} · {when(coordinator!.last_failure_at)}</strong></div>}
          {coordinator!.consecutive_failures>0&&<p className="health-note" role="status">{coordinator!.consecutive_failures} consecutive tick failures. The error text is withheld from this view.</p>}
        </div>
        <div className="health-block">
          <div className="health-block-head"><h3>Workspace jobs</h3><button className="text-link" onClick={onOpenRuns}>Open experiments</button></div>
          <div className="health-counts">
            {(["pending","running","failed","done"] as const).map(state=><div key={state}><span>{state}</span><strong>{jobs![state]}</strong></div>)}
          </div>
          {jobs!.failed>0&&<p className="health-note" role="status">Job error text is withheld here. Open the workspace run and request history for details.</p>}
          {coordinator!.status==="unknown"&&<p className="health-note" role="status">No completed scheduler tick has been observed yet.</p>}
          {coordinator!.status==="stale"&&<p className="health-note" role="status">The last successful tick is older than the coordinator freshness window.</p>}
        </div>
        <div className="health-block">
          <div className="health-block-head"><h3>Account cache</h3><div className="health-actions"><span className={`pill ${statusClass(accounts!.status)}`}>{statusLabel(accounts!.status)}</span><button className="text-link" onClick={onOpenConnections}>Open Connections</button></div></div>
          {accounts!.status==="unavailable"?<p className="health-note">{accounts!.reason||"Account cache status is unavailable."}</p>:<>
            <div className="setting-line"><span>Cached snapshots</span><strong>{accounts!.account_count??"Unknown"}</strong></div>
            <div className="setting-line"><span>Stale / quota / sessions</span><strong>{accounts!.stale_account_count??"?"} / {accounts!.quota_stale_count??"?"} / {accounts!.sessions_stale_count??"?"}</strong></div>
            <div className="setting-line"><span>Observed range</span><strong>{observedRange}</strong></div>
            {accounts!.discovery_error&&<p className="health-note" role="status">{accounts!.discovery_error}</p>}
            {refreshJobs&&<p className="health-note" role="status">Recent refresh jobs: {refreshJobs.counts_by_state.failed} failed of {refreshJobs.sampled_count} sampled (up to {refreshJobs.sample_limit}).</p>}
            {refreshJobs?.recent_failures.map((failure,index)=><p className="health-failure" key={`${failure.updated_at||"unknown"}-${index}`}>{when(failure.updated_at)} · {failure.reason}</p>)}
            {accounts!.status==="unknown"&&<p className="health-note">Account cache freshness is unknown until an observation is saved.</p>}
          </>}
        </div>
      </div>
      <p className="health-updated">Snapshot checked {when(visible.checked_at)} ({age(visible.checked_at)}){loading?" · checking for updates":""}</p>
    </>}
  </section>;
}
