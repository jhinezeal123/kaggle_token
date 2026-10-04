import {useEffect, useRef, useState} from "react";
import {
  ApiError, NotionNotesHistory, NotionNotesRevision, NotionNotesStatus, Workspace,
  notionNotesHistory, notionNotesStatus, refreshNotionNotes,
} from "./api";

/**
 * Cached imported team notes for the selected run: one collapsed section in the run inspector.
 *
 * Cached reads only. This panel never contacts Notion, never queues a job on its own and never
 * writes: it renders the local projection the API serves, so a provider outage cannot change what
 * is shown. The single owner control queues one bounded import through the released route; the
 * polling that follows is bounded cached GETs of this same projection.
 */
const POLL_MS = 3000, POLL_BUDGET_MS = 60_000, HISTORY_PAGE = 20, HISTORY_MAX_PAGES = 5;

const stateLabel:Record<string,string> = {
  OFF:"Off · nothing imported", PENDING:"Refresh queued", RUNNING:"Reading the mapped page",
  IMPORTED:"Imported", STALE:"Accepted value kept", WAITING_USER:"Needs a person", ERROR:"Import error",
};
/** Sanitized server categories (the API allowlist), rendered as a plain-language family. */
const reasonLabel:Record<string,string> = {
  NOTION_NOTES_PROPERTY_MISSING:"The mapped page has no Notes property",
  NOTION_NOTES_PROPERTY_TYPE:"The Notes property is not rich text",
  NOTION_NOTES_PAGE_UNREADABLE:"The mapped page is no longer readable",
  NOTION_NOTES_PAGE_IDENTITY:"The mapped page no longer carries this run's identity",
  NOTION_NOTES_MENTION_LIMIT:"The provider cannot return the whole value (inline mention limit)",
  NOTION_NOTES_INCOMPLETE:"The provider reported this read as incomplete",
  NOTION_NOTES_MALFORMED:"The Notes value is not a readable rich-text value",
  NOTION_NOTES_OVERSIZED:"The value is longer than the platform's 8000-character bound",
  NOTION_NOTES_UNSAFE:"The value could not be safely redacted",
  NOTION_NOTES_ACTOR_REVOKED:"The owner who requested this import no longer has permission",
  NOTION_NOTES_ACTOR_MISSING:"The import carries no captured requester",
  NOTION_FORBIDDEN:"The Notion integration cannot read this page",
  NOTION_UNAUTHORIZED:"The Notion integration is not authorised for this page",
  NOTION_NOT_FOUND:"The mapped page was not found",
  NOTION_TIMEOUT:"The provider read was interrupted",
  NOTION_RATE_LIMITED:"The provider asked the coordinator to slow down",
  NOTION_UNAVAILABLE:"The provider was unavailable",
  NOTION_INVALID_RESPONSE:"The provider returned an unusable response",
  NOTION_INTERNAL:"The import failed inside the coordinator",
};
const family = (category?:string|null) => (category?reasonLabel[category]||"Reported category (see below)":"");
const denied = (error:unknown) => error instanceof ApiError && [401,403,404].includes(error.status);
const readErrorText = (error:unknown) => {
  if(error instanceof DOMException&&error.name==="TimeoutError")
    return "The cached read did not answer within 30 seconds. Check the coordinator and try again.";
  return error instanceof Error?error.message:"Cached team-notes state could not be read.";
};
/** Coarse age of one recorded observation; never a promise about the next one. */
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
const when = (value?:string|null) => value ? new Date(value).toLocaleString([], {dateStyle:"medium",timeStyle:"short"}) : "not recorded";
const revisionLabel = (source?:string|null, complete?:boolean|null) =>
  source==="empty"?"accepted empty":source==="diagnostic"?"diagnostic":complete===false?"not complete":"complete";

/** The one cached line the collapsed toggle shows. */
function summaryLine(status:NotionNotesStatus|null, loading:boolean, accessDenied:boolean, readError:string) {
  if(accessDenied)return "unavailable to your workspace membership";
  if(!status)return loading?"reading cached state…":readError?"last read failed":"cached state for this run";
  if(!status.enabled)return "Off · team-notes import is disabled for this workspace";
  if(status.state==="OFF")
    return status.current_revision!==null
      ? "recorded under an older binding revision · nothing is shown"
      : "never imported for this run";
  const parts=[stateLabel[status.state]||status.state];
  if(status.current_revision!==null)
    parts.push(`accepted rev #${status.current_revision} · ${revisionLabel(status.current_source,status.current_complete)}`);
  if(status.partial_revision!==null)parts.push(`diagnostic #${status.partial_revision}`);
  if(status.conflict)parts.push("both sides changed");
  parts.push(`author ${status.notes_author||"unknown"}`);
  parts.push(`last attempt ${age(status.observed_at)}`);
  return parts.join(" · ");
}

export function NotionNotesPanel({workspaceId,runId,workspaceRole,canAdminIntegrations,actorId}:{
  workspaceId:string;runId:string;workspaceRole?:Workspace["role"];canAdminIntegrations?:boolean;actorId?:string;
}) {
  const [status,setStatus]=useState<NotionNotesStatus|null>(null);
  const [loading,setLoading]=useState(true);
  const [readError,setReadError]=useState("");
  const [accessDenied,setAccessDenied]=useState(false);
  const [reload,setReload]=useState(0);
  const [busy,setBusy]=useState(false);
  const [polling,setPolling]=useState(false);
  const [budgetExpired,setBudgetExpired]=useState(false);
  const [actionError,setActionError]=useState("");
  const [notice,setNotice]=useState("");
  const [historyOpen,setHistoryOpen]=useState(false);
  const [history,setHistory]=useState<NotionNotesHistory|null>(null);
  const [historyBusy,setHistoryBusy]=useState(false);
  const [historyError,setHistoryError]=useState("");
  const [historyHasMore,setHistoryHasMore]=useState(false);
  const [refreshRun,setRefreshRun]=useState(0);
  const scopeRef=useRef("");            // the mounted workspace:run this component may still write for
  const epochRef=useRef(0);             // generation within that scope; only ever grows
  const abortRef=useRef<AbortController|null>(null);
  const busyRef=useRef(false);          // read synchronously, so a same-frame second click cannot post
  const historyPagesRef=useRef(0);
  const historyHoldRef=useRef("");      // the scope#generation whose history request is in flight
  const pollTimerRef=useRef(0);
  // Both the workspace role and the server capability are required: a cached role alone never
  // authorises an import that spends the shared private Notion credential. The API re-checks the
  // same rule server-side, so this only decides whether the control is offered.
  const owner=workspaceRole==="owner"&&canAdminIntegrations===true;
  // The actor identity is part of the scope, not just the role: two distinct people can hold the
  // same role and the same capability in this workspace, and neither may inherit the other's
  // cached text, history, error or busy state.
  const actorKey=`${actorId||""}|${workspaceRole||""}:${canAdminIntegrations===true}`;

  /* The scope+generation fence. It is the only thing allowed to publish: every continuation of a
     read, a write or a poll checks it, so a response held across a workspace, run or actor change
     cannot paint text, history, an error or a busy state into the current panel. */
  const current = (scope:string,epoch:number) => scopeRef.current===scope&&epochRef.current===epoch;

  async function read(scope:string,epoch:number,controller:AbortController,budgetMs?:number) {
    setLoading(true);
    // An automatic poll read may not outlive the polling budget: it is clamped to the time that is
    // actually left, and the clamp aborts only this one cached GET -- never the scope or the job.
    const budget=budgetMs==null?null:AbortSignal.timeout(Math.max(1,budgetMs));
    const signal=budget?AbortSignal.any([controller.signal,budget]):controller.signal;
    try{
      const next=await notionNotesStatus(workspaceId,runId,signal);
      if(!current(scope,epoch))return null;
      setStatus(next);setReadError("");setAccessDenied(false);
      return next;
    }catch(error){
      if(controller.signal.aborted||!current(scope,epoch))return null;
      // The poll budget ran out mid-read: that is a local stop, not a server failure, so it never
      // becomes an error banner and never replaces the last complete text.
      if(budget?.aborted)return null;
      if(denied(error)){
        setStatus(null);setAccessDenied(true);
        setReadError(error instanceof ApiError&&error.status===401
          ? "Sign in again to view this run's imported team notes."
          : "This run's imported team notes are unavailable to your current workspace membership.");
        return null;
      }
      // A failed read never clears the last good text: the cached projection stays on screen.
      setReadError(readErrorText(error));
      return null;
    }finally{
      if(current(scope,epoch))setLoading(false);
    }
  }

  // A new workspace, run or actor is a new scope: bump the generation, abort what the previous
  // scope had in flight, reset every scoped field and start exactly one cached read this
  // selection. Nothing from the previous scope can survive or be painted.
  useEffect(()=>{
    if(!workspaceId||!runId)return;
    const scope=`${workspaceId}:${runId}:${actorKey}`;
    scopeRef.current=scope;
    epochRef.current+=1;
    abortRef.current?.abort();
    const controller=new AbortController();
    abortRef.current=controller;
    const epoch=epochRef.current;
    setStatus(null);setLoading(true);setReadError("");setAccessDenied(false);
    setBusy(false);busyRef.current=false;setPolling(false);setBudgetExpired(false);
    setActionError("");setNotice("");
    setHistoryOpen(false);setHistory(null);setHistoryBusy(false);setHistoryError("");
    setHistoryHasMore(false);historyPagesRef.current=0;historyHoldRef.current="";
    void read(scope,epoch,controller);
    return ()=>{
      if(scopeRef.current===scope)scopeRef.current="";
      controller.abort();
      window.clearTimeout(pollTimerRef.current);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  },[workspaceId,runId,actorKey,reload]);

  /* One owner action: queue the bounded import the released route already defines. It is never
     retried automatically, and one write is held at a time through the ref. */
  async function queueRefresh(){
    const scope=scopeRef.current,controller=abortRef.current;
    if(!owner||busyRef.current||!scope||!controller||scope!==`${workspaceId}:${runId}:${actorKey}`)return;
    const epoch=epochRef.current;
    busyRef.current=true;setBusy(true);setActionError("");setNotice("");setBudgetExpired(false);
    setNotice("Queueing a bounded team-notes import for this run…");
    try{
      const result=await refreshNotionNotes(workspaceId,runId,controller.signal);
      if(!current(scope,epoch))return;
      setStatus(result);
      setNotice(result.job_id
        ? `Import queued as ${result.job_id}. The coordinator lane reads the mapped page next; this panel keeps reading the cached record and never waits on Notion.`
        : "The import was accepted. This panel keeps reading the cached record.");
      setRefreshRun(value=>value+1);
    }catch(error){
      if(controller.signal.aborted||!current(scope,epoch))return;
      // A refusal explains the existing owner action (binding off, page not mapped, role not the
      // configured coordinator owner); nothing is fabricated and no import is claimed.
      setActionError(denied(error)
        ? "Your workspace role cannot queue a team-notes import. Only the workspace owner with the configured coordinator capability can."
        : readErrorText(error));
      setNotice("");
    }finally{
      if(current(scope,epoch)){busyRef.current=false;setBusy(false);}
    }
  }

  /* The only timer in this panel: while the import the user just queued is pending, read the
     cached projection every 3 s for at most 60 s, then stop and say so. It is cancelled with the
     scope, on unmount and when the job settles. Idle and collapsed panels hold no timer. */
  useEffect(()=>{
    if(!refreshRun)return;
    const scope=scopeRef.current,controller=abortRef.current;
    if(!scope||!controller)return;
    const epoch=epochRef.current;
    const deadline=Date.now()+POLL_BUDGET_MS;
    let alive=true,settled=false,timedOut=false;
    setPolling(true);
    const wait=(ms:number)=>new Promise<void>(resolve=>{pollTimerRef.current=window.setTimeout(resolve,ms);});
    void (async()=>{
      while(alive&&current(scope,epoch)){
        const left=deadline-Date.now();
        if(left<=0){timedOut=true;break;}
        await wait(Math.min(POLL_MS,left));
        if(!alive||!current(scope,epoch))return;
        // The wake-up that lands on or after the deadline ends the budget instead of spending one
        // more cached GET, so no request ever starts at or after the 60 s edge.
        if(Date.now()>=deadline){timedOut=true;break;}
        const next=await read(scope,epoch,controller,deadline-Date.now());
        if(!alive||!current(scope,epoch))return;
        if(next&&next.state!=="PENDING"&&next.state!=="RUNNING"){
          settled=true;
          setNotice(next.job_id
            ? `Import ${next.job_id} is no longer pending. The cached record below is what the coordinator stored.`
            : "The queued import is no longer pending. The cached record below is what the coordinator stored.");
          break;
        }
        if(Date.now()>=deadline){timedOut=true;break;}
      }
      if(!alive||!current(scope,epoch))return;
      setPolling(false);
      // Truth at the budget edge: the job is not cancelled and was not declared failed. Only the
      // scope fence above cancels; the deadline is this page's own local stop.
      if(timedOut||(!settled&&Date.now()>=deadline))setBudgetExpired(true);
    })();
    return ()=>{alive=false;window.clearTimeout(pollTimerRef.current);};
    // eslint-disable-next-line react-hooks/exhaustive-deps
  },[refreshRun]);

  async function checkStatus(){
    const scope=scopeRef.current,controller=abortRef.current;
    if(!scope||!controller||!current(scope,epochRef.current))return;
    const epoch=epochRef.current;
    const next=await read(scope,epoch,controller);
    if(!current(scope,epoch))return;
    // Truth after a manual read: a still-pending import keeps both the honest note and the control.
    setBudgetExpired(Boolean(next&&(next.state==="PENDING"||next.state==="RUNNING")));
  }

  /* Disclosure-driven history: one bounded cached page per open, paged with the API's own
     `after_revision`, appended in observed order. Nothing is fetched until the user opens it. */
  async function loadHistory(more:boolean){
    const scope=scopeRef.current,controller=abortRef.current;
    if(!scope||!controller)return;
    // The generation is captured *before* the request is issued and compared with that captured
    // value afterwards, so a page that returns after a read-generation reset (a retry or an actor
    // change) is discarded instead of resetting a newer request's busy flag.
    const epoch=epochRef.current;
    if(!current(scope,epoch))return;
    const token=`${scope}#${epoch}`;
    if(historyHoldRef.current===token)return;   // same-frame double click: one request per generation
    historyHoldRef.current=token;
    const after=more&&history&&history.revisions.length
      ? history.revisions[history.revisions.length-1].revision : 0;
    setHistoryBusy(true);setHistoryError("");
    try{
      const page=await notionNotesHistory(workspaceId,runId,after,HISTORY_PAGE,controller.signal);
      if(!current(scope,epoch))return;
      setHistory(old=>more&&old
        ?{...page,revisions:[...old.revisions,...page.revisions]}
        :page);
      historyPagesRef.current+=1;
      // "More exists" is the length of the page just read, never the cumulative count: a full page
      // means later revisions may follow, a short page is the end of the recorded history.
      setHistoryHasMore(page.revisions.length===HISTORY_PAGE);
    }catch(error){
      if(controller.signal.aborted||!current(scope,epoch))return;
      setHistoryError(readErrorText(error));
    }finally{
      if(historyHoldRef.current===token)historyHoldRef.current="";
      if(current(scope,epoch))setHistoryBusy(false);
    }
  }

  const retryRead=()=>{setAccessDenied(false);setReadError("");setLoading(true);setReload(value=>value+1);};
  const hasHistory=Boolean(history&&history.revisions.length);
  const moreHistory=Boolean(history&&historyHasMore&&historyPagesRef.current<HISTORY_MAX_PAGES);

  return <details className="notion-notes" aria-busy={loading||busy||polling}>
    <summary>Notion team notes<small>{summaryLine(status,loading,accessDenied,readError)}</small></summary>
    <div className="notion-notes-body">
      <p className="notion-note">Team-owned <code>Notes</code> text imported from this run's mapped Notion page.
        This section reads the cached local record only: it does not contact Notion and it never changes this run.</p>

      {loading&&!status&&!accessDenied&&<p className="notion-message" role="status">Loading cached team-notes state…</p>}
      {accessDenied&&<div className="alert error" role="alert">
        <strong>Imported team notes unavailable</strong>
        <span>{readError}</span>
        <button className="button mini subtle" onClick={retryRead}>Retry read</button>
      </div>}
      {!accessDenied&&readError&&<div className="alert error" role="alert">
        <strong>Cached team-notes state could not be read</strong>
        <span>{readError}{status?" Showing the last cached state; the text below is unchanged.":""}</span>
        <button className="button mini subtle" onClick={retryRead}>Retry read</button>
      </div>}

      {status&&!accessDenied&&<>
        <div className="notion-status-grid">
          <div><span>Import state</span><strong>{status.enabled?(stateLabel[status.state]||status.state):"Off · binding disabled"}</strong>
            {status.partial_revision!==null&&<span className="notion-state notion-state-stale_binding">newer read is a diagnostic</span>}
            {status.state==="OFF"&&status.current_revision!==null&&
              <span className="notion-state notion-state-stale_binding">older binding revision</span>}</div>
          <div><span>Accepted revision</span><strong>{status.current_revision===null?"none recorded":`#${status.current_revision} · ${revisionLabel(status.current_source,status.current_complete)}${status.current_chars===null?"":` · ${status.current_chars} chars`}`}</strong>
            {status.current_truncated&&<span className="notion-state notion-state-error">bounded excerpt</span>}</div>
          <div><span>Author</span><strong>{(status.notes_author||"unknown")==="unknown"?"Unknown · never inferred":String(status.notes_author)}</strong>
            <span className="notion-state">page editor (not the notes author): {status.page_editor_id||"not recorded"}</span></div>
          <div><span>Last attempt observed</span><strong>{when(status.observed_at)} · {age(status.observed_at)}</strong>
            <span className="notion-state">latest provider attempt, not the last complete import</span></div>
          <div><span>Local run notes since import</span><strong>{status.platform_changed_since_observation?"changed":"unchanged"}</strong>
            <span className="notion-state">local run notes and comments only</span></div>
          <div><span>Two-sided change</span><strong>{status.conflict?"recorded":"none recorded"}</strong></div>
        </div>

        {!status.enabled&&<p className="notion-message">Team-notes import is off because this workspace's Notion binding is disabled, so no import is queued and nothing below is new. An owner can bind a parent page and initialize the run collection in the Notion run mirror above, then queue one import here.</p>}
        {status.enabled&&status.state==="OFF"&&status.current_revision===null&&
          <p className="notion-message">Nothing has been imported for this run yet. An owner can queue one bounded import below; the run's Notion page must already be acknowledged in the run mirror above.</p>}
        {status.enabled&&status.state==="OFF"&&status.current_revision!==null&&
          <p className="notion-message">The last import for this run was recorded under an earlier integration binding revision, so none of its text is shown here. Re-bind and re-map this run above, then queue one import.</p>}
        {status.state==="PENDING"&&<p className="notion-message" role="status">One durable import is queued for this run. This panel reads the cached record; the provider is contacted by the coordinator lane, never by this page.</p>}
        {status.state==="RUNNING"&&<p className="notion-message" role="status">The coordinator lane is reading this run's mapped page. The accepted text below is the last complete value until that read is recorded.</p>}

        <h4 className="notion-notes-heading">Accepted team notes</h4>
        {status.current_revision===null
          ? <p className="notion-message">No accepted revision is recorded for this run, so there is no imported text to show. A refused or partial read never becomes an accepted value.</p>
          : status.current_source==="empty"
            ? <p className="notion-message">The <code>Notes</code> property on the mapped page is present and empty. Revision #{status.current_revision} records an accepted, complete empty value — this is not a missing property and not a failed import.</p>
            : <pre className="notion-notes-text">{status.current_text??""}</pre>}

        {status.partial_revision!==null&&<div className="notion-notes-diagnostic">
          <h4 className="notion-notes-heading">Current diagnostic · revision #{status.partial_revision}</h4>
          <p className="notion-message">{family(status.partial_reason)||"The latest provider read was not complete"}.
            It is not an accepted value and it does not replace the accepted text above.</p>
          {status.partial_text?<pre className="notion-notes-text notion-notes-partial">{status.partial_text}</pre>
            :<p className="notion-note">No bounded excerpt was stored with this diagnostic.</p>}
          {status.required_action&&<p className="notion-note">{status.required_action}</p>}
        </div>}

        {status.error_category&&<div className="alert error" role="alert">
          <strong>{family(status.error_category)||"The last import was refused"}</strong>
          <span>{status.required_action||"Resolve the cause in Notion, then queue one import again."}
            {" "}Reported category: {status.error_category}.</span>
        </div>}

        {status.conflict&&<div className="alert warning" role="status">
          <strong>Both sides changed since the last import</strong>
          <span>The imported Notion value and this run's own notes or comments both moved between two observations.
            The two values are recorded side by side: this is a durable conflict record, not a merge.</span>
        </div>}
        {status.platform_changed_since_observation&&!status.conflict&&
          <p className="notion-note" role="status">This run's local notes or comments changed since the accepted revision was imported. The imported text above is unchanged; queueing another import is what records a new remote observation.</p>}

        {owner?<div className="notion-owner-controls">
          <div className="notion-actions">
            <button className="button mini primary" disabled={busy||polling||!status.enabled}
              aria-busy={busy||polling} onClick={()=>void queueRefresh()}>
              {busy?"Queueing…":polling?"Import pending…":"Refresh from Notion"}</button>
            {(budgetExpired||polling)&&<button className="button mini subtle" disabled={loading} onClick={()=>void checkStatus()}>
              {loading?"Checking…":"Check status"}</button>}
          </div>
          <small>Owner only. One bounded, coalescing import is queued for the selected run; it reads the team-owned
            <code> Notes</code> property and never writes to Notion.</small>
          {!status.enabled&&<p className="notion-note">The binding is disabled, so queueing is refused before anything is created. Enable it in the Notion run mirror above first.</p>}
          {budgetExpired&&<p className="notion-note" role="status">Still pending after 60 seconds of cached reads. This panel stopped polling on its own;
            the queued import is neither cancelled nor failed. Use <strong>Check status</strong> to read the cached state again.</p>}
        </div>:<p className="notion-note">{workspaceRole==="owner"
          ?"You own this workspace, but an import spends the shared Notion credential, which only the configured coordinator owner may queue. Cached imported notes stay visible to your membership."
          :"Only the workspace owner with the configured coordinator capability can queue an import. Cached imported notes stay visible to your membership."}</p>}

        {actionError&&<div className="alert error" role="alert"><span>{actionError}</span></div>}
        {notice&&<p className="notion-notice" role="status">{notice}</p>}

        <details className="notion-notes-history" open={historyOpen}
          onToggle={event=>{
            const open=event.currentTarget.open;
            if(open===historyOpen)return;
            setHistoryOpen(open);
            if(open&&!history)void loadHistory(false);
          }}>
          <summary>Observed revision history<small>cached, oldest first{history?.revisions.length?` · ${history.revisions.length} shown`:" · first 20"}</small></summary>
          <div className="notion-notes-body">
            {historyBusy&&!hasHistory&&<p className="notion-message" role="status">Loading cached revisions…</p>}
            {historyError&&<div className="alert error" role="alert">
              <strong>Cached revision history could not be read</strong>
              <span>{historyError}</span>
              <button className="button mini subtle" onClick={()=>void loadHistory(false)}>Retry history</button>
            </div>}
            {history&&!hasHistory&&!historyBusy&&<p className="notion-message">No revision has been recorded for this run yet.</p>}
            {hasHistory&&<ol className="notion-notes-revisions">
              {history!.revisions.map((item:NotionNotesRevision)=><li key={item.revision}>
                <div className="notion-notes-revision-head">
                  <strong>#{item.revision}</strong>
                  <span className={`notion-state notion-state-${item.complete?"synced":"waiting_user"}`}>
                    {item.source} · {item.complete?"complete":"not complete"}</span>
                  <span className="notion-note">observed {when(item.observed_at)}</span>
                  <span className="notion-note">editor {item.page_editor_id||"not recorded"}</span>
                  {item.truncated&&<span className="notion-state notion-state-error">bounded excerpt</span>}
                </div>
                {item.partial_reason&&<p className="notion-note">{family(item.partial_reason)||item.partial_reason}</p>}
                {item.text?<pre className="notion-notes-text">{item.text}</pre>
                  :<p className="notion-message">Recorded as an empty value.</p>}
              </li>)}
            </ol>}
            {hasHistory&&moreHistory&&<div className="notion-actions">
              <button className="button mini subtle" disabled={historyBusy} onClick={()=>void loadHistory(true)}>
                {historyBusy?"Loading…":`Load next revisions (${HISTORY_PAGE} later ones)`}</button>
            </div>}
            {hasHistory&&!moreHistory&&historyHasMore&&historyPagesRef.current>=HISTORY_MAX_PAGES&&
              <p className="notion-note">This history view is limited to the oldest
                {" "}{HISTORY_MAX_PAGES*HISTORY_PAGE} cached revisions ({HISTORY_MAX_PAGES} pages of
                {" "}{HISTORY_PAGE}). More revisions may exist; anything beyond this limit stays in the
                {" "}workspace file.</p>}
          </div>
        </details>
      </>}
    </div>
  </details>;
}
