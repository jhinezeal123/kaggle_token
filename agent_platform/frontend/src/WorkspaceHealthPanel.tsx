import {useEffect, useRef, useState} from "react";
import {memberStatus, request, MemberCliStatus, WorkspaceHealth, workspacePath} from "./api";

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
  const [copyState,setCopyState]=useState<"idle"|"copied"|"failed">("idle");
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

  // The connector block reads the caller's OWN status endpoint. Fall back to the health snapshot
  // only when that endpoint is not served yet, so a writer is never dependent on owner-only
  // diagnostics to find out whether their own connector is visible.
  // Every stored snapshot carries the workspace it was read for. The block renders only when that
  // key equals the workspace on screen right now, so switching workspaces can never show the
  // previous workspace's connection or command while the new read is still in flight. The alive
  // guard below fences a late response; this key fences already-stored state.
  const [ownConnector,setOwnConnector]=useState<{workspaceId:string;status:MemberCliStatus}|null>(null);
  const [ownConnectorError,setOwnConnectorError]=useState<{workspaceId:string;message:string}|null>(null);
  useEffect(()=>{
    if(!workspaceId)return;
    let alive=true;let polling=false;
    const poll=async()=>{
      if(document.visibilityState!=="visible"||polling)return;
      polling=true;
      try{
        const result=await memberStatus(workspaceId);
        if(alive){setOwnConnector({workspaceId,status:result});setOwnConnectorError(null);}
      }catch(reason){
        if(alive){setOwnConnector(null);setOwnConnectorError({workspaceId,message:(reason as Error).message});}
      }finally{polling=false;}
    };
    void poll();
    const timer=window.setInterval(()=>void poll(),10000);
    return()=>{alive=false;window.clearInterval(timer);};
  },[workspaceId,reload]);

  const coordinator=visible?.coordinator;
  const jobs=visible?.jobs;
  const accounts=visible?.accounts;
  // Only the exact current workspace's read is ever rendered.
  const ownStatus=ownConnector?.workspaceId===workspaceId?ownConnector.status:null;
  const ownError=ownConnectorError?.workspaceId===workspaceId?ownConnectorError.message:"";
  const member=ownStatus||visible?.member_cli;
  const memberSource=ownStatus?"own":visible?.member_cli?"health":"none";
  const memberState=!member?"unknown":!member.enabled?"disabled":member.connected?"connected":"waiting";
  const memberLabel={connected:"Connected",waiting:"Waiting for your connector",disabled:"Off on this coordinator",unknown:"Not reported"}[memberState];
  // The documented CLI template. Only two values are filled from context the page already knows
  // (this coordinator's own origin and the selected workspace); the rest stay explicit
  // placeholders because the frontend must not invent an executable or a profile name.
  const memberCommand=[
    "python -m agent_platform.apps.cli",
    "--project <checkout>",
    `--api ${window.location.origin}`,
    `--workspace ${workspaceId}`,
    "member work",
    "--profile <local-profile>",
  ].join(" ");
  const copyCommand=async()=>{
    try{await navigator.clipboard.writeText(memberCommand);setCopyState("copied");}
    catch{setCopyState("failed");}
    window.setTimeout(()=>setCopyState("idle"),6000);
  };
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
      <div className="health-columns">
        <div className="health-block member-block">
          <div className="health-block-head">
            <h3>Your member connector</h3>
            <span className={`pill ${memberState==="connected"?"local":memberState==="waiting"?"waiting":"unavailable"}`} role="status">{memberLabel}</span>
          </div>
          <p className="health-note">Runs your own stage jobs on your own machine instead of the coordinator's.</p>
          {!member&&<p className="health-note">{ownError
            ?"Your connector state could not be read from this coordinator."
            :"This coordinator does not report member connector state yet."}</p>}
          {member&&memberSource==="health"&&<p className="health-note">Read from the workspace health snapshot.</p>}
          {member&&<>
            <div className="setting-line"><span>Profile</span><strong>{member.profile}</strong></div>
            <div className="setting-line"><span>Last seen from your machine</span><strong>{member.last_seen?`${when(member.last_seen)} (${age(member.last_seen)})`:"No connection from your machine yet"}</strong></div>
            <div className="setting-line"><span>Limits this coordinator enforces</span><strong>{member.max_minutes} min · {member.max_repairs} repairs</strong></div>
            {memberState==="disabled"&&<p className="health-note" role="status">This coordinator was started without the member connector enabled, so a member-local request cannot be served here yet.</p>}
            {memberState==="waiting"&&<p className="health-note" role="status">A member-local request will wait for you. Start the connector below on your own machine, keep it running, then submit again. Nothing runs on the coordinator in the meantime.</p>}
            {member.hint&&<p className="health-note" role="status">{member.hint}</p>}
            <div className="member-command"><code>{memberCommand}</code>
              <button className="button subtle" onClick={()=>void copyCommand()} aria-label="Copy the member connector command">{copyState==="copied"?"Copied":copyState==="failed"?"Copy failed":"Copy command"}</button>
            </div>
            {copyState==="failed"&&<p className="health-note member-copy-failed" role="alert">Copy failed — select command</p>}
            <p className="health-note">Replace <code>&lt;checkout&gt;</code> with the folder you cloned this project into, and <code>&lt;local-profile&gt;</code> with the local agent CLI profile configured on your machine. Run it there, in the foreground.</p>
          </>}
        </div>
      </div>
  </section>;
}
