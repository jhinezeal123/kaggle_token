import {useEffect, useRef, useState} from "react";
import {ApiError, NotionRunStatus, NotionWorkspaceStatus, request, Workspace, workspacePath} from "./api";
import {NotionLogMirrorPanel} from "./NotionLogMirrorPanel";

const when = (value?:string|null) => value ? new Date(value).toLocaleString([], {dateStyle:"medium",timeStyle:"short"}) : "Not recorded";
const statusLabel:Record<NotionRunStatus["status"],string> = {
  DISABLED:"Off · needs setup",UNMAPPED:"No run page yet",STALE_BINDING:"Older binding",
  UNCERTAIN:"Page create uncertain",PENDING:"Sync pending",SYNCED:"Synced",
  WAITING_USER:"Needs a person",ERROR:"Sync error",RUNNING:"Syncing",
};
const collectionLabel = (state?:string|null) => ({
  DISABLED:"Off",CONFIGURED:"Not initialized",QUEUED:"Initialize queued",CREATE_INTENT:"Creating",
  READY:"Ready",WAITING_USER:"Needs a person",ERROR:"Error",
}[state||""]||state||"Unknown");
// Versions are only comparable when the cached page belongs to the current binding.
const versionedStates = new Set<NotionRunStatus["status"]>(["SYNCED","PENDING","RUNNING","WAITING_USER","ERROR","UNCERTAIN"]);
const errorText = (error:unknown) => error instanceof Error ? error.message : "Cached Notion status could not be read.";
const denied = (error:unknown) => error instanceof ApiError && [401,403,404].includes(error.status);

function safeNotionUrl(value?:string|null) {
  if(!value)return null;
  try {
    const url=new URL(value);
    const host=url.hostname.toLowerCase();
    return url.protocol==="https:" && (host==="notion.so"||host.endsWith(".notion.so")||host==="notion.com"||host.endsWith(".notion.com")) ? url.href : null;
  } catch { return null; }
}

type OwnerAction = ""|"binding"|"collection"|"sync";

export function NotionRunMirrorPanel({workspaceId,runId,workspaceRole,canAdminIntegrations}:{
  workspaceId:string;runId:string;workspaceRole?:Workspace["role"];canAdminIntegrations?:boolean;
}) {
  const [binding,setBinding]=useState<NotionWorkspaceStatus|null>(null);
  const [mirror,setMirror]=useState<NotionRunStatus|null>(null);
  const [loadError,setLoadError]=useState("");
  const [accessDenied,setAccessDenied]=useState(false);
  const [loading,setLoading]=useState(true);
  const [reload,setReload]=useState(0);
  const [parentPageId,setParentPageId]=useState("");
  const [parentDirty,setParentDirty]=useState(false);
  const [confirmCollectionAbsent,setConfirmCollectionAbsent]=useState(false);
  const [confirmRunAbsent,setConfirmRunAbsent]=useState(false);
  const [busyAction,setBusyAction]=useState<OwnerAction>("");
  const [actionError,setActionError]=useState("");
  const [actionNotice,setActionNotice]=useState("");
  const pollingRef=useRef(false);
  const activeRef=useRef(false);
  const titleId=`notion-mirror-title-${runId}`;
  const endpoint=`${workspacePath(workspaceId)}/notion`;
  const runEndpoint=`${workspacePath(workspaceId)}/runs/${encodeURIComponent(runId)}/notion`;
  // Server capability wins: workspace ownership alone never authorises shared private credentials.
  const owner=canAdminIntegrations??(workspaceRole==="owner");
  const actionBusy=busyAction!=="";
  const actionBlocked=actionBusy||Boolean(binding?.pending);

  activeRef.current=Boolean(binding?.pending||mirror?.pending||mirror?.status==="RUNNING");

  useEffect(()=>{
    if(!parentDirty)setParentPageId(binding?.parent_page_id||"");
  },[binding?.parent_page_id,parentDirty]);

  // One read per tick: never overlap an in-flight request, and pause while the tab is hidden.
  useEffect(()=>{
    if(!workspaceId||!runId)return;
    let alive=true,deniedAccess=false,timer=0;
    const schedule=()=>{
      if(alive&&!deniedAccess&&document.visibilityState==="visible")
        timer=window.setTimeout(()=>void poll(),activeRef.current?3000:10000);
    };
    const poll=async()=>{
      if(!alive||deniedAccess||document.visibilityState!=="visible")return;
      if(pollingRef.current){schedule();return;}
      pollingRef.current=true;
      if(!binding)setLoading(true);
      try{
        const [nextBinding,nextMirror]=await Promise.all([
          request<NotionWorkspaceStatus>(endpoint),request<NotionRunStatus>(runEndpoint),
        ]);
        // A coordinator answer that omits the mirror state is kept explicitly unknown rather than
        // left undefined, so one missing field cannot blank the whole workbench. Nothing is guessed:
        // an absent state is reported as UNCERTAIN, which is the same wording this panel already uses
        // for a mirror whose outcome the server could not confirm.
        const held = nextMirror && typeof nextMirror.status === "string"
          ? nextMirror : {...(nextMirror||{}), status: "UNCERTAIN" as const};
        if(alive){setBinding(nextBinding);setMirror(held);setLoadError("");setAccessDenied(false);}
      }catch(error){
        if(alive){
          if(denied(error)){
            deniedAccess=true;setBinding(null);setMirror(null);setAccessDenied(true);
            setLoadError(error instanceof ApiError&&error.status===401?"Sign in again to view this run.":"This run is unavailable to your current workspace membership.");
          }else setLoadError(errorText(error));
        }
      }finally{
        pollingRef.current=false;
        if(alive){setLoading(false);schedule();}
      }
    };
    const onVisibility=()=>{
      if(document.visibilityState==="visible"){window.clearTimeout(timer);void poll();}
    };
    void poll();
    document.addEventListener("visibilitychange",onVisibility);
    return()=>{alive=false;window.clearTimeout(timer);document.removeEventListener("visibilitychange",onVisibility);};
  },[workspaceId,runId,endpoint,runEndpoint,reload]);

  function retryRead(){setAccessDenied(false);setLoadError("");setLoading(true);setReload(value=>value+1);}

  async function ownerAction(kind:Exclude<OwnerAction,"">,method:"PUT"|"POST",path:string,body:Record<string,unknown>,notice:(result:NotionWorkspaceStatus)=>string){
    if(!owner||actionBusy)return;
    setBusyAction(kind);setActionError("");setActionNotice("");
    try{
      const result=await request<NotionWorkspaceStatus>(path,{method,body:JSON.stringify(body)});
      setBinding(result);setActionNotice(notice(result));setReload(value=>value+1);
    }catch(error){
      setActionError(denied(error)?"Your workspace role cannot change the Notion mirror.":errorText(error));
    }finally{setBusyAction("");}
  }

  async function saveBinding(){
    if(!parentPageId.trim())return;
    await ownerAction("binding","PUT",endpoint,{parent_page_id:parentPageId.trim()},()=>{
      setParentDirty(false);
      return "Notion parent page saved. Initialize the run collection when the integration can reach that page.";
    });
  }

  async function initializeCollection(){
    if(!binding?.enabled||binding.collection_state==="READY"||(binding.collection_state==="WAITING_USER"&&!confirmCollectionAbsent))return;
    await ownerAction("collection","POST",`${endpoint}/initialize`,{confirm_absent:confirmCollectionAbsent},result=>{
      setConfirmCollectionAbsent(false);
      return result.job_id?`Collection initialization queued as ${result.job_id}.`:"Collection initialization was accepted.";
    });
  }

  async function syncRuns(){
    if(!binding?.enabled||binding.collection_state!=="READY"||(mirror?.status==="UNCERTAIN"&&!confirmRunAbsent))return;
    await ownerAction("sync","POST",`${endpoint}/sync`,{confirm_absent_run_id:mirror?.status==="UNCERTAIN"?runId:null},result=>{
      setConfirmRunAbsent(false);
      return result.job_id?`Workspace run sync queued as ${result.job_id}. It covers every run in this workspace, not only this one; cached state stays visible while it runs.`:"Workspace run sync was accepted.";
    });
  }

  const pageUrl=safeNotionUrl(mirror?.page_url);
  const collectionUrl=binding?.collection_state==="READY"?safeNotionUrl(binding.database_url||mirror?.collection_url):null;
  const acknowledged=mirror?.acknowledged_version??null;
  const desired=mirror?.desired_version??null;
  const showVersions=Boolean(mirror&&versionedStates.has(mirror.status));
  const localDirty=Boolean(mirror&&showVersions&&(acknowledged===null||mirror.current_run_version>acknowledged));
  const waitingCollection=binding?.collection_state==="WAITING_USER";
  const uncertainRun=mirror?.status==="UNCERTAIN";

  return <section className="notion-panel" aria-labelledby={titleId} aria-busy={loading||actionBusy}>
    <div className="notion-panel-head">
      <div><h3 id={titleId}>Notion run mirror</h3>
        <p className="muted">Notion sync status and links for this workspace, from the last cached acknowledgement. It does not contact Notion or change this run.</p></div>
      {mirror&&<span className={`notion-state notion-state-${mirror.status.toLowerCase()}`} role="status">{statusLabel[mirror.status]}</span>}
    </div>
    {loading&&!binding&&!accessDenied&&<p className="notion-message" role="status">Loading cached Notion status…</p>}
    {loadError&&<div className="alert error" role="alert">
      <strong>{accessDenied?"Notion status unavailable":"Cached Notion status could not be read"}</strong>
      <span>{loadError}{binding&&mirror?" Showing the last cached status.":""}</span>
      <button className="button mini subtle" onClick={retryRead}>Retry read</button>
    </div>}
    {accessDenied&&!binding&&<p className="notion-message">No cached mirror state or owner action is shown for this selection.</p>}
    {binding&&mirror&&!accessDenied&&<>
      <div className="notion-status-grid">
        <div><span>Notion run page</span><strong>{pageUrl?<a href={pageUrl} target="_blank" rel="noreferrer">Open Notion page</a>
          :mirror.status==="STALE_BINDING"?"No page in the current binding"
          :mirror.status==="UNMAPPED"?"No page mapped yet":mirror.status==="DISABLED"?"Mirroring is off":"No page link"}</strong></div>
        <div><span>Run collection</span><strong>{collectionUrl?<a href={collectionUrl} target="_blank" rel="noreferrer">Open Notion collection</a>:collectionLabel(binding.collection_state)}</strong></div>
        <div><span>Local run version</span><strong>Local v{mirror.current_run_version} · {mirror.status==="DISABLED"?"mirroring is off"
          :mirror.status==="UNMAPPED"?"no page in this binding"
          :mirror.status==="STALE_BINDING"?"page belongs to an older binding"
          :acknowledged===null?"not yet acknowledged":`acknowledged v${acknowledged}`}</strong>
          {localDirty&&<span className="notion-state notion-state-pending">local version newer than Notion</span>}</div>
        <div><span>Binding</span><strong>Current v{binding.binding_version}{mirror.mirror_binding_version===null?" · no page handle":` · page from v${mirror.mirror_binding_version}`}</strong></div>
        <div><span>Last completed sync</span><strong>{when(binding.last_sync_at)}</strong></div>
      </div>
      {mirror.status==="DISABLED"&&<p className="notion-message">Notion mirroring is currently off for this workspace, so no new sync will be queued. This panel reports the last recorded local binding only: a page mirrored while a binding was enabled may still exist in Notion. An owner can bind a parent page and initialize the run collection to resume mirroring.</p>}
      {mirror.status==="UNMAPPED"&&<p className="notion-message">The mirror is configured, but this local run has no Notion page recorded in the current binding. An owner can sync the current binding to create and map it.</p>}
      {mirror.status==="STALE_BINDING"&&<p className="notion-message">The cached page handle for this run belongs to binding v{mirror.mirror_binding_version}, and the workspace binding is now v{binding.binding_version}. No page link is offered because it would point at the older binding. An owner can sync the current binding to map this run again.</p>}
      {mirror.status==="PENDING"&&<p className="notion-message" role="status">This local run is at v{mirror.current_run_version} while Notion has acknowledged {acknowledged===null?"no version yet":`v${acknowledged}`}. The mirrored page stays behind this local record until a sync is acknowledged.</p>}
      {mirror.status==="UNCERTAIN"&&<p className="notion-message">Whether the Notion page for this run was created is unresolved. Inspect the run collection in Notion before confirming that the page is absent; nothing is re-sent automatically.</p>}
      {mirror.status==="WAITING_USER"&&<p className="notion-message" role="status">{mirror.required_action||"The last Notion sync stopped and needs an owner decision."}</p>}
      {mirror.status==="ERROR"&&<p className="notion-message" role="alert">{mirror.required_action||"The last Notion sync failed. Local run data is unchanged; resolve the cause and sync again."}</p>}
      {mirror.error_category&&<p className="notion-note">Reported category: {mirror.error_category}</p>}
      {mirror.status==="RUNNING"&&<p className="notion-message" role="status">A durable local sync job is running. This panel shows cached state and does not wait on Notion.</p>}
      {mirror.status==="SYNCED"&&<p className="notion-message">Notion acknowledged this run at v{acknowledged}. A later local change would show here as pending until it is acknowledged in turn.</p>}
      {binding.error_category&&<p className="notion-note">Workspace-level sync error: {binding.error_category}</p>}
      {showVersions&&desired!==null&&desired!==acknowledged&&<p className="notion-note">Mirror revision v{desired} is recorded locally but has not been acknowledged by Notion yet.</p>}
      {owner?<div className="notion-owner-controls">
        <label className="notion-parent-field">Notion parent page UUID
          <input aria-label="Notion parent page UUID" value={parentPageId} onChange={event=>{setParentPageId(event.target.value);setParentDirty(true);}} placeholder="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx" autoComplete="off" spellCheck={false}/>
        </label>
        <small>Owner only. The parent page must already be shared with the workspace’s Notion integration.</small>
        <div className="notion-actions">
          <button className="button mini subtle" onClick={()=>void saveBinding()} disabled={actionBlocked||!parentPageId.trim()} aria-busy={busyAction==="binding"}>{busyAction==="binding"?"Saving…":"Save parent page"}</button>
          <button className="button mini subtle" onClick={()=>void initializeCollection()} disabled={actionBlocked||!binding.enabled||binding.collection_state==="READY"||(waitingCollection&&!confirmCollectionAbsent)} aria-busy={busyAction==="collection"}>{busyAction==="collection"?"Starting…":binding.collection_state==="READY"?"Collection ready":"Initialize collection"}</button>
          <button className="button mini primary" onClick={()=>void syncRuns()} disabled={actionBlocked||!binding.enabled||binding.collection_state!=="READY"||(uncertainRun&&!confirmRunAbsent)} aria-busy={busyAction==="sync"}>{busyAction==="sync"?"Queueing…":"Sync workspace runs"}</button>
        </div>
        <small>Sync covers every run in this workspace, not just the selected run. The selected run is named only when confirming an uncertain page create.</small>
        {waitingCollection&&<label className="notion-confirm"><input type="checkbox" checked={confirmCollectionAbsent} onChange={event=>setConfirmCollectionAbsent(event.target.checked)}/>I inspected the bound Notion page and confirmed the run collection is absent.</label>}
        {uncertainRun&&<label className="notion-confirm"><input type="checkbox" checked={confirmRunAbsent} onChange={event=>setConfirmRunAbsent(event.target.checked)}/>I inspected the run collection and confirmed this run’s page is absent.</label>}
      </div>:<p className="notion-note">Only workspace owners can change the Notion binding or queue mirror jobs. This is the cached state visible to your membership.</p>}
      {actionError&&<div className="alert error" role="alert"><span>{actionError}</span></div>}
      {actionNotice&&<p className="notion-notice" role="status">{actionNotice}</p>}
      <NotionLogMirrorPanel workspaceId={workspaceId} runId={runId} workspaceRole={workspaceRole}
        canAdminIntegrations={canAdminIntegrations}/>
    </>}
  </section>;
}
