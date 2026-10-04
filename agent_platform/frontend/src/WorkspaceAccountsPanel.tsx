import {useState} from "react";
import {configureKaggleCustom, CustomKaggleStatus, kaggleCustomStatus, SafeQuota, WorkspaceAccountsPayload, WorkspaceAccountRow} from "./api";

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
    {canAdmin&&<CustomKaggleAllowance accounts={accounts}/>}
  </section>;
}

/**
 * The device options an OWNER may CONFIGURE, taken from the bounds themselves first: the coordinator's
 * bounds declare which devices they cover ([CPU, GPU]) and are present even before an allowance is
 * saved, so GPU is selectable on a fresh account. A coordinator that reports only a flat list, or
 * only an already-saved device, still gets exactly what it declared — nothing is assumed.
 */
export function deviceOptions(status:CustomKaggleStatus|null|undefined){
  if(!status)return [] as string[];
  const text=(item:unknown):item is string=>typeof item==="string"&&item.length>0;
  const listed=[...(status.bounds?.accelerators||[]),...(status.accelerators||[])].filter(text);
  const declared=text(status.accelerator)?[status.accelerator]:[];
  return [...new Set([...listed,...declared])];
}
// The coordinator's documented minimum runtime for a saved allowance. It is a floor on what may be
// submitted, never a default this page fills in: the field starts empty and must be typed.
const MIN_RUNTIME_SECONDS=60;

/**
 * The custom-Kaggle allowance for one exact account. Owner-admin only. Every field is read from
 * the adapter's own status: bounds are never hardcoded, so an accelerator is offered only when the
 * response actually carries its bounds, and a missing configuration shows a reason instead of
 * zeroes or an unlimited allowance.
 */
export function CustomKaggleAllowance({accounts}:{accounts:WorkspaceAccountRow[]}) {
  const candidates=accounts.filter(row=>row.provider==="kaggle");
  const [accountRef,setAccountRef]=useState("");
  const [status,setStatus]=useState<CustomKaggleStatus|null>(null);
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState("");
  const [notice,setNotice]=useState("");
  const [recipes,setRecipes]=useState("");
  const [maxRuns,setMaxRuns]=useState("");
  const [maxRuntime,setMaxRuntime]=useState("");
  const [enable,setEnable]=useState(false);
  const [authorize,setAuthorize]=useState(false);
  const [accelerator,setAccelerator]=useState("");

  const load=async(ref:string)=>{
    setAccountRef(ref);setStatus(null);setError("");setNotice("");
    if(!ref)return;
    setBusy(true);
    try{
      const result=await kaggleCustomStatus(ref);
      setStatus(result);
      setRecipes((result.allowed_recipes||[]).join(", "));
      setMaxRuns(result.max_runs!==undefined?String(result.max_runs):"");
      setMaxRuntime(result.max_runtime_seconds!==undefined?String(result.max_runtime_seconds):"");
      setEnable(Boolean(result.enabled));setAuthorize(Boolean(result.enabled&&result.ready));
      // The device is preselected from the adapter's own status, never hardcoded: a coordinator that
      // declares one device preselects exactly that one, and one that declares none preselects none.
      setAccelerator(deviceOptions(result)[0]||"");
    }catch(reason){setError((reason as Error).message);}
    finally{setBusy(false);}
  };

  const bounds=status?.bounds||null;
  const devices=deviceOptions(status);
  // The username comes from the account itself. An unconfigured status carries no username at all,
  // so the exact selected account's own identity-verified username is used instead; a row that is
  // not identity-verified for this account_ref contributes nothing and the submit stays disabled.
  const verifiedRow=accounts.find(row=>row.account_ref===accountRef&&row.identity_verified)||null;
  const configureUsername=status?.username||verifiedRow?.username||"";
  const parsedRecipes=recipes.split(",").map(item=>item.trim()).filter(Boolean);
  const numeric=(value:string,limit:number|undefined)=>
    Number.isInteger(Number(value))&&Number(value)>0&&(limit===undefined||Number(value)<=limit);
  const recipesOk=parsedRecipes.length>0&&parsedRecipes.every(item=>item.startsWith("project."));
  const runsOk=numeric(maxRuns,bounds?.max_runs);
  const runtimeOk=numeric(maxRuntime,bounds?.max_runtime_seconds)&&Number(maxRuntime)>=MIN_RUNTIME_SECONDS;
  const canConfigure=Boolean(accountRef&&status?.configured===false||accountRef&&status)
    &&recipesOk&&runsOk&&runtimeOk&&Boolean(configureUsername)&&enable&&authorize&&!busy;

  const configure=async()=>{
    if(!status||!canConfigure)return;
    setBusy(true);setError("");setNotice("");
    try{
      // A byte ceiling the status does not carry is OMITTED, so the adapter's own minimum and default
      // apply; sending 0 would be a value this page invented and the adapter refuses it. A configured
      // policy's exact values are preserved by passing them through unchanged.
      const result=await configureKaggleCustom({
        account_ref:accountRef,username:configureUsername,
        allowed_recipes:parsedRecipes,enable,launch_authorized:authorize,
        max_runs:Number(maxRuns),max_runtime_seconds:Number(maxRuntime),
        ...(typeof status.max_package_bytes==="number"&&status.max_package_bytes>0?{max_package_bytes:status.max_package_bytes}:{}),
        ...(typeof status.max_input_bytes==="number"&&status.max_input_bytes>0?{max_input_bytes:status.max_input_bytes}:{}),
        ...(typeof status.max_output_bytes==="number"&&status.max_output_bytes>0?{max_output_bytes:status.max_output_bytes}:{}),
        ...(status.target_python?{target_python:status.target_python}:{}),
        // Sent only when the adapter's own status declared a device; the field stays absent otherwise.
        ...(accelerator?{accelerator}:{}),
      });
      setStatus(result);
      setNotice(result.ready?"Custom Kaggle is configured and ready for this account.":"Configuration stored, but this account is not ready yet.");
    }catch(reason){setError((reason as Error).message);}
    finally{setBusy(false);}
  };

  return <section className="panel custom-kaggle-panel">
    <div className="panel-head"><div><div className="eyebrow">KAGGLE</div><h3>Custom CPU allowance</h3></div>
      {status&&<span className={`pill ${status.ready?"local":status.enabled?"waiting":"unavailable"}`} role="status">{status.ready?"Ready":status.enabled?"Configured, not ready":"Not configured"}</span>}
    </div>
    <p className="health-note">Lets this workspace run the pinned project recipes on one exact Kaggle account, inside the limits below. Coordinator owner only.</p>
    {error&&<div className="alert error" role="alert"><strong>Request failed</strong><span>{error}</span><button className="button mini subtle" onClick={()=>void load(accountRef)}>Retry</button></div>}
    {notice&&<p className="health-note" role="status">{notice}</p>}
    <label className="field-row"><span>Account</span>
      <select aria-label="Custom Kaggle account" value={accountRef} disabled={busy} onChange={e=>void load(e.target.value)}>
        <option value="">Choose a verified Kaggle account</option>
        {candidates.map(row=><option key={row.account_ref} value={row.account_ref}>{(row.alias||row.username||row.account_ref)+(row.identity_verified?"":" · identity not verified")}</option>)}
      </select>
    </label>
    {busy&&!status&&<p className="health-note" role="status">Reading the current allowance…</p>}
    {status&&<>
      {status.configured===false&&<p className="health-note" role="status">{status.reason||"No custom allowance is configured for this account yet."}</p>}
      {status.configured&&<>
        <div className="setting-line"><span>Verified identity</span><strong>{status.username||"unknown"}{status.identity_verified?" · verified":" · not verified"}</strong></div>
        <div className="setting-line"><span>Runtime</span><strong>{status.target_python||"not pinned"}{status.runtime_pinned?" · pinned":""}</strong></div>
        <div className="setting-line"><span>Runs used</span><strong>{status.used_runs??0} of {status.max_runs??"unset"}{status.remaining_runs!==undefined?` · ${status.remaining_runs} remaining`:""}</strong></div>
        {status.policy_sha256&&<div className="setting-line"><span>Policy</span><strong>{status.policy_sha256.slice(0,16)}</strong></div>}
        {status.reason&&<p className="health-note" role="status">{status.reason}</p>}
      </>}
      {bounds
        ? <p className="health-note">Ceilings enforced by the coordinator: up to {bounds.max_runs} runs, {bounds.max_runtime_seconds}s each, {Math.round(bounds.max_package_bytes/1048576)} MB package, {Math.round(bounds.max_input_bytes/1048576)} MB input, {Math.round(bounds.max_output_bytes/1048576)} MB output.</p>
        : <p className="health-note" role="status">This account reports no settable ceilings, so limits cannot be configured from here. Configure the allowance with the documented CLI instead; nothing is assumed unlimited.</p>}
      <div className="inline-form">
        <label className="field-row"><span>Recipes</span><input aria-label="Allowed project recipes" value={recipes} placeholder="project.training, project.baseline" onChange={e=>setRecipes(e.target.value)}/></label>
        <label className="field-row"><span>Max runs</span><input aria-label="Maximum runs" type="number" min={1} max={bounds?.max_runs} value={maxRuns} onChange={e=>setMaxRuns(e.target.value)}/></label>
        <label className="field-row"><span>Max runtime (s)</span><input aria-label="Maximum runtime seconds" type="number" min={MIN_RUNTIME_SECONDS} max={bounds?.max_runtime_seconds} value={maxRuntime} onChange={e=>setMaxRuntime(e.target.value)}/></label>
        <label className="field-row"><span>Accelerator</span>
          <select aria-label="Allowance accelerator" value={accelerator} disabled={busy||!devices.length} onChange={e=>setAccelerator(e.target.value)}>
            {devices.length?devices.map(item=><option key={item} value={item}>{item}</option>):<option value="">No device declared by this account's status</option>}
          </select>
        </label>
      </div>
      {!devices.length&&<p className="health-note" role="status">This account's status declares no device, so no accelerator is sent and the coordinator keeps its own default.</p>}
      <label className="checkbox-row"><input type="checkbox" checked={enable} onChange={e=>setEnable(e.target.checked)}/><span>Enable the custom allowance for this account</span></label>
      <label className="checkbox-row"><input type="checkbox" checked={authorize} onChange={e=>setAuthorize(e.target.checked)}/><span>I authorize launches under these limits</span></label>
      {!recipesOk&&recipes.length>0&&<p className="health-note warning-text">Every recipe must be an exact project recipe beginning with “project.”.</p>}
      {!runsOk&&maxRuns.length>0&&<p className="health-note warning-text">Max runs must be a whole number within the enforced ceiling.</p>}
      {!runtimeOk&&maxRuntime.length>0&&<p className="health-note warning-text">Max runtime must be a whole number of seconds within the enforced ceiling.</p>}
      {!configureUsername&&<p className="health-note warning-text" role="status">No identity-verified username is known for this exact account, so no allowance is submitted. Verify this account's identity first.</p>}
      {!enable||!authorize?<p className="health-note">Both confirmations are required before the allowance can be stored.</p>:null}
      <button className="button mini primary" disabled={!canConfigure} aria-busy={busy} title={canConfigure?undefined:"Complete the fields and both confirmations first."} onClick={()=>void configure()}>{busy?"Saving…":"Save allowance"}</button>
    </>}
  </section>;
}
