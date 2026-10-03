import {useState} from "react";
import {SafeQuota, WorkspaceAccountsPayload, WorkspaceAccountRow} from "./api";

/** Canonical hours only. Unknown units are labelled instead of guessed, and never formatted blindly. */
function quotaText(quota:SafeQuota|undefined):string|null {
  if(!quota) return null;
  if("available" in quota) {
    return quota.reason ? `Quota not reported · ${quota.reason}` : "Quota not reported in hours by this account snapshot";
  }
  const hours=(value:number)=>Number.isFinite(value)?`${value.toFixed(1)}h`:"—";
  return `${hours(quota.remaining_h)} remaining of ${hours(quota.total_h)} · ${hours(quota.used_h)} used`;
}

function rowState(row:WorkspaceAccountRow):{label:string;tone:string} {
  if(row.state==="ready"&&row.launch_ready) return {label:"Ready to launch",tone:"available"};
  if(row.state==="ready") return {label:"Not launchable now",tone:"waiting"};
  if(row.state==="stale") return {label:"Cached snapshot stale",tone:"waiting"};
  return {label:"Unavailable",tone:"unavailable"};
}

/**
 * Presentation for the workspace-scoped accounts and grants. The read, the loading/error state and
 * every mutation belong to the parent, which owns the single scoped request per workspace: this
 * component runs no poller and opens no request of its own.
 */
export function WorkspaceAccountsPanel({workspaceId,workspaceName,canAdmin,payload,lastGood,loading,error,onRefresh,onClearError,onGrant,onRevoke,grantCandidates}:{
  workspaceId:string;workspaceName:string;canAdmin:boolean;
  payload:WorkspaceAccountsPayload|null;lastGood:WorkspaceAccountsPayload|null;loading:boolean;error:string;
  onRefresh:()=>void;onClearError:()=>void;
  onGrant:(accountRef:string)=>Promise<unknown>;onRevoke:(accountRef:string)=>Promise<unknown>;
  grantCandidates?:Array<{account_ref:string; label:string}>;
}) {
  const [busy,setBusy]=useState<Record<string,boolean>>({});
  const [notice,setNotice]=useState("");
  const [candidate,setCandidate]=useState("");

  async function mutate(accountRef:string, work:()=>Promise<unknown>, success:string){
    if(busy[accountRef]) return;
    setBusy(current=>({...current,[accountRef]:true})); setNotice(""); onClearError();
    try{
      await work();
      setNotice(success);           // the parent already refreshed its scoped read
    }catch{/* the parent owns the error surface for a failed mutation */}
    finally{setBusy(current=>({...current,[accountRef]:false}));}
  }

  const caps=payload?.capabilities;
  const accounts=payload?.accounts||[];
  const stale=!payload&&Boolean(lastGood);
  return <section className="panel workspace-accounts" aria-labelledby="workspace-accounts-title">
    <div className="panel-head">
      <div><div className="eyebrow">GRANTED KAGGLE ACCOUNTS</div><h2 id="workspace-accounts-title">{workspaceName||"Selected workspace"}</h2></div>
      <button className="button subtle" onClick={onRefresh} disabled={!workspaceId||loading}>{loading?"Refreshing…":"Refresh"}</button>
    </div>
    <p className="intro">Grants are per workspace and authorize new launches only; revoking never stops a running job.</p>
    {error&&<div className="alert error" role="alert"><strong>Could not complete request</strong><span>{error}</span>{stale&&<span>Showing the last successful read of {lastGood!.accounts.length} granted account(s); it may be out of date and authorizes nothing.</span>}<button onClick={onRefresh}>Retry</button></div>}
    {notice&&<div className="alert success" role="status">{notice}<button onClick={()=>setNotice("")} aria-label="Dismiss">×</button></div>}
    {caps&&<div className="capability-strip" aria-label="Server capabilities for this workspace">
      <span>Authorization</span>
      <b className={caps.can_launch_kaggle?"on":"off"}>launch kaggle</b>
      <b className={caps.can_admin_accounts?"on":"off"}>admin accounts</b>
      <b className={caps.can_admin_integrations?"on":"off"}>admin integrations</b>
      <b className={caps.can_run_local?"on":"off"}>local execution</b>
      <b className={caps.can_edit_workload?"on":"off"}>edit workload</b>
      <b className={caps.can_cancel_own_run?"on":"off"}>cancel own run</b>
    </div>}
    {!workspaceId&&<div className="empty-state compact-empty"><strong>No workspace selected</strong><small>Select or create a workspace to see its granted accounts.</small></div>}
    {workspaceId&&!payload&&!loading&&error&&<div className="empty-state compact-empty"><strong>Account access unavailable</strong><small>This workspace's accounts and capabilities could not be read, so no launch or grant action is offered here. Retry above.</small></div>}
    {workspaceId&&payload&&!accounts.length&&<div className="empty-state compact-empty"><strong>No account granted to this workspace</strong><small>{canAdmin?"Grant an existing verified account so members of this workspace can launch a reviewed Kaggle run.":"A coordinator owner must grant an exact account before Kaggle launches are available here."}</small></div>}
    {workspaceId&&canAdmin&&grantCandidates&&grantCandidates.length>0&&<div className="inline-form grant-form">
      <label className="sr-only" htmlFor={`grant-${workspaceId}`}>Account to grant to this workspace</label>
      <select id={`grant-${workspaceId}`} value={candidate} onChange={e=>setCandidate(e.target.value)}>
        <option value="">Grant an existing verified account to this workspace</option>
        {grantCandidates.map(item=><option key={item.account_ref} value={item.account_ref}>{item.label}</option>)}
      </select>
      <button className="button mini primary" aria-busy={Boolean(candidate&&busy[candidate])} disabled={!candidate||Boolean(busy[candidate])} onClick={()=>void (async()=>{
        const target=candidate;
        await mutate(target,()=>onGrant(target),`Grant recorded for ${target}. Members of this workspace may now launch that exact account.`);
        if(target===candidate)setCandidate("");
      })()}>{candidate&&busy[candidate]?"Working…":"Grant"}</button>
    </div>}
    <div className="account-grid">{accounts.map(row=>{
      const state=rowState(row), pending=Boolean(busy[row.account_ref]), quota=row.quota?Object.entries(row.quota):[];
      return <article className="account-card" key={row.account_ref}>
        <div className="provider-mark" aria-hidden="true">K</div>
        <div>
          <strong>{row.alias||row.username||row.account_ref}</strong>
          <small>{row.account_ref}{row.username?` · ${row.username}`:""}</small>
          <span className={`pill ${state.tone}`}>{state.label}</span>
          {row.unavailable_reason&&<small role="status">{row.unavailable_reason}</small>}
          {!row.launch_ready&&<small>Launch capability withheld for this account</small>}
          {quota.map(([kind,value])=><small key={kind}>{kind.toUpperCase()} · {quotaText(value)}</small>)}
          {row.quota_stale&&<small role="status">Quota snapshot is stale; ask the coordinator to refresh it.</small>}
          {row.sessions_stale&&<small role="status">Active-session snapshot is stale.</small>}
          <small>{row.observed_at?`Observed ${new Date(row.observed_at).toLocaleString([], {dateStyle:"medium",timeStyle:"short"})}`:"Never observed"}{row.active_sessions==null?"":` · ${row.active_sessions} active session(s)`}</small>
          {row.capabilities.length>0&&<small>Rights: {row.capabilities.join(", ")}</small>}
        </div>
        {canAdmin&&<button className="button mini" aria-busy={pending} disabled={pending} onClick={()=>void mutate(row.account_ref,()=>onRevoke(row.account_ref),`Grant revoked for ${row.account_ref}. New launches are blocked; running jobs are untouched.`)}>{pending?"Working…":"Revoke"}</button>}
      </article>;
    })}</div>
  </section>;
}
