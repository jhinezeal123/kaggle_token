import {FormEvent, useCallback, useEffect, useMemo, useRef, useState} from "react";
import {API, AccountRefreshJob, ApprovalTarget, approveProposalRun, CustomKaggleStatus, Experiment, grantWorkspaceAccount, KaggleAccount, kaggleCustomStatus, MeCapabilities, ProposalReport, request, requestExecutions, RequestExecutionAttempt, revokeWorkspaceAccount, Run, RuntimeDescriptor, setCSRF, Workspace, WorkspaceAccountsPayload, workspacePath} from "./api";
import {WorkspaceHealthPanel} from "./WorkspaceHealthPanel";
import {WandbTrackingPanel} from "./WandbTrackingPanel";
import {NotionRunMirrorPanel} from "./NotionRunMirrorPanel";
import {NotionNotesPanel} from "./NotionNotesPanel";
import {WorkspaceAccountsPanel} from "./WorkspaceAccountsPanel";

type Section = "Experiments" | "Resources" | "Settings";
type Identity = {id:string; csrf_token:string|null; mode:string; runtime?:RuntimeDescriptor|null; capabilities?:MeCapabilities; member_cli_enabled?:boolean};
const NO_GLOBAL_CAPS:MeCapabilities = {can_admin_accounts:false, can_create_workspace:false};
type Config = {baseline:Record<string, unknown>; data:Record<string, unknown>; evaluation:Record<string, unknown>};
type LogPage = {items:Array<{sequence:number;created_at:string;level:string;text:string}>;next_cursor:number;gap?:boolean;retained_from?:number};
type Artifact = {id:string;kind:string;relative_path:string;sha256:string;size_bytes:number;metadata:string|Record<string,unknown>};
// Fields the server persists on a research request. created_by is the request owner the
// approval endpoint checks, baseline_id pins the proposal to one workspace experiment, and
// report carries the validated proposal pins. The reviewed diff bytes are not addressable
// through any endpoint, so the UI shows pins and hashes and never claims the code was read.
type RequestRecord = {id:string;text:string;task_kind:string;status:string;agent_profile?:string;waiting_reason?:string;required_action?:string;missing_items?:string[];stages:Array<{stage:string;state:string;detail:string}>;created_by?:string;autonomy?:string;baseline_id?:string;metrics_allowed?:boolean;evaluation?:Record<string,unknown>|null;data_spec?:Record<string,unknown>;diff_sha256?:string;files?:string[];report?:ProposalReport};

// Owner approval intents. The key is minted once per exact launch scope (workspace, request,
// actor and the pinned proposal identity) and persisted BEFORE the first POST, so an ambiguous
// transport failure or a page reload reuses the SAME key instead of opening a second launch
// intent. Only public identifiers, pins and the key are stored: never a credential, a source
// byte or a prompt byte.
const APPROVAL_STORE_VERSION=1;
const APPROVAL_STORE_KEY=`ailab.proposal-approvals.v${APPROVAL_STORE_VERSION}`;
const APPROVAL_BODY={confirm:true};
// `target` is the exact launch target the POST carried. It is optional only so a record written by
// the previous build stays readable instead of making the whole store unusable; a record that has
// one is frozen, and a retry replays that stored target rather than whatever the selectors say now.
type ApprovalRecord={workspaceId:string;requestId:string;actorId:string;proposalIdentity:string;bodyHash:string;key:string;target?:ApprovalTarget;runId?:string;acceptedAt?:string};
type ApprovalStore={version:number;records:Record<string,ApprovalRecord>};
const approvalId=(workspaceId:string,requestId:string,actorId:string)=>`${workspaceId}\u0000${requestId}\u0000${actorId}`;
// FNV-1a: a synchronous, dependency-free digest, used only to fingerprint the proposal pins and
// the approval body. The server's own intent hash remains the authority on key reuse.
function stableDigest(value:string){let hash=0x811c9dc5;for(let i=0;i<value.length;i++){hash^=value.charCodeAt(i);hash=Math.imul(hash,0x01000193)>>>0;}return hash.toString(16).padStart(8,"0");}
function proposalIdentityOf(req:RequestRecord){return `${req.task_kind}|${req.baseline_id||""}|${req.diff_sha256||req.report?.diff_sha256||""}|${String(req.metrics_allowed)}`;}
// The digest covers the launch target as well as the fixed body, so an approval aimed at one
// provider, account or accelerator can never be reused for a different one: changing a selector
// makes the stored record's fingerprint differ, which is refused rather than replayed.
const approvalBodyHash=(target:ApprovalTarget)=>stableDigest(JSON.stringify({...APPROVAL_BODY,provider:target.provider,account_ref:target.provider==="kaggle"?(target.account_ref||""):"",accelerator:target.accelerator||""}));
// The server accepts an approval key matching [A-Za-z0-9._:-]{1,160} (main.py:478). A random UUID
// needs no escaping inside that charset and carries 122 random bits, so two keys minted here are
// not expected to collide in practice; that is a practical bound, not a promise about a store
// this page could not read.
const newApprovalKey=()=>`proposal:${crypto.randomUUID()}`;
// A parsed record is only trusted when every field it will be used for is present and sane. A
// record that fails this check makes the whole store unusable instead of being reused for a
// different intent.
function isApprovalRecord(value:unknown):value is ApprovalRecord{
  if(!value||typeof value!=="object")return false;
  const record=value as Partial<ApprovalRecord>;
  if(typeof record.workspaceId!=="string"||!record.workspaceId)return false;
  if(typeof record.requestId!=="string"||!record.requestId)return false;
  if(typeof record.actorId!=="string"||!record.actorId)return false;
  if(typeof record.proposalIdentity!=="string"||!record.proposalIdentity)return false;
  if(typeof record.bodyHash!=="string"||!record.bodyHash)return false;
  if(typeof record.key!=="string"||!/^[A-Za-z0-9._:-]{1,160}$/.test(record.key))return false;
  // A stored target is only trusted when it is exactly one of the two shapes the POST can carry:
  // "local" with no selectors at all, or "kaggle" naming one exact account. Anything else would be
  // replayed as a body this page cannot vouch for, so it fails the whole store closed instead.
  if(record.target!==undefined){
    const target=record.target as Partial<ApprovalTarget>|null;
    if(!target||typeof target!=="object"||Array.isArray(target))return false;
    if(target.provider!=="local"&&target.provider!=="kaggle")return false;
    if(target.provider==="local"&&(target.account_ref!==undefined||target.accelerator!==undefined))return false;
    if(target.provider==="kaggle"&&(typeof target.account_ref!=="string"||!target.account_ref))return false;
    if(target.account_ref!==undefined&&typeof target.account_ref!=="string")return false;
    if(target.accelerator!==undefined&&(typeof target.accelerator!=="string"||!target.accelerator))return false;
  }
  if(record.runId!==undefined&&typeof record.runId!=="string")return false;
  if(record.acceptedAt!==undefined&&typeof record.acceptedAt!=="string")return false;
  return true;
}
function readApprovalStore():ApprovalStore|null{
  try{
    const raw=window.localStorage.getItem(APPROVAL_STORE_KEY);
    if(raw===null)return {version:APPROVAL_STORE_VERSION,records:{}};
    const parsed=JSON.parse(raw) as Partial<ApprovalStore>;
    if(!parsed||typeof parsed!=="object"||Array.isArray(parsed))return null;
    if(parsed.version!==APPROVAL_STORE_VERSION)return null;
    if(!parsed.records||typeof parsed.records!=="object"||Array.isArray(parsed.records))return null;
    const records:Record<string,ApprovalRecord>={};
    for(const [id,value] of Object.entries(parsed.records)){
      // Fail the whole store closed on one unusable record or a mis-keyed entry. Nothing is
      // dropped, repaired or rewritten: minting a second key for an approval the server may
      // already have accepted under a key this page cannot read is the exact duplicate the store
      // exists to prevent.
      if(!isApprovalRecord(value))return null;
      if(id!==approvalId(value.workspaceId,value.requestId,value.actorId))return null;
      records[id]=value;
    }
    return {version:APPROVAL_STORE_VERSION,records};
  }catch{return null;}
}
function writeApprovalRecord(record:ApprovalRecord):boolean{
  if(!isApprovalRecord(record))return false;
  const store=readApprovalStore();
  if(!store)return false;
  try{
    window.localStorage.setItem(APPROVAL_STORE_KEY,JSON.stringify({version:APPROVAL_STORE_VERSION,records:{...store.records,[approvalId(record.workspaceId,record.requestId,record.actorId)]:record}}));
    return true;
  }catch{return false;}
}
// Reuse the persisted key only when it belongs to this exact proposal and approval body. Anything
// else describes a different intent, so this fails closed and leaves the stored record untouched:
// replacing it could launch the same proposal twice under two keys.
//
// `frozen` is the target the caller must actually post. When the stored record already carries one,
// the stored target wins over whatever the selectors show now: an unknown result is retried with the
// same body under the same key, so a reload or a moved selector cannot turn one approval into two
// different launch intents.
function sameApprovalTarget(a:ApprovalTarget,b:ApprovalTarget){
  if(a.provider!==b.provider)return false;
  if(a.provider==="local")return true;
  return (a.account_ref||"")===(b.account_ref||"")&&(a.accelerator||"")===(b.accelerator||"");
}
function approvalIntentFor(workspaceId:string,requestId:string,actorId:string,proposalIdentity:string,target:ApprovalTarget){
  const bodyHash=approvalBodyHash(target);
  const existing=readApprovalStore()?.records[approvalId(workspaceId,requestId,actorId)];
  if(existing){
    if(existing.proposalIdentity===proposalIdentity&&existing.bodyHash===bodyHash&&existing.target)
      return {key:existing.key,existing,conflict:false,bodyHash,frozen:existing.target,reason:""};
    if(existing.proposalIdentity===proposalIdentity&&existing.bodyHash===bodyHash&&!existing.target){
      // A record written before the target was stored. Only a local launch is provably the same
      // intent: the previous build's default was local, and its body carried no selectors at all.
      // A Kaggle launch cannot be proven to reuse that key, so it is refused instead of guessed.
      if(target.provider==="local")return {key:existing.key,existing,conflict:false,bodyHash,frozen:{provider:"local" as const},reason:""};
      return {key:"",existing:null,conflict:true,bodyHash,frozen:null,
        reason:"An approval for this proposal was already stored by an earlier build without recording its launch target, so a Kaggle launch from here cannot be proven to reuse that key. The stored record was kept. Retry as a local approval, or inspect this workspace's run history and reload."};
    }
    if(existing.target&&!sameApprovalTarget(existing.target,target))
      return {key:"",existing:null,conflict:true,bodyHash,frozen:null,
        reason:"This proposal already has an approval stored for a different launch target, so this one was not sent and the stored key was kept. A stored approval is never replaced, because the server may already have launched it."};
    return {key:"",existing:null,conflict:true,bodyHash,frozen:null,
      reason:"This proposal does not match the approval already stored for it in this browser, so the launch was not sent and the stored key was kept. Inspect this workspace's run history and reload; do not clear site data, which would discard a key the server may already have accepted."};
  }
  return {key:newApprovalKey(),existing:null,conflict:false,bodyHash,frozen:target,reason:""};
}
// The device an account's own allowance declares, read verbatim. Nothing is invented: when the
// status reports no device, no accelerator is offered and none is sent.
function acceleratorsOf(status:CustomKaggleStatus|null|undefined){
  if(!status)return [] as string[];
  const listed=Array.isArray(status.accelerators)?status.accelerators.filter(item=>typeof item==="string"&&item.length>0):[];
  const declared=typeof status.accelerator==="string"&&status.accelerator?[status.accelerator]:[];
  return [...new Set([...listed,...declared])];
}
// A run proves this proposal was already accepted when the immutable execution spec it was launched
// from names this exact request and actor, and when its pinned workspace, baseline experiment and
// proposal diff still match. The launch key is deliberately not required: a local key can be
// unreadable or lost, and the persisted spec is the server's own record of what was launched.
// A manual run from the same experiment is never proof, because it carries no research_proposal pin.
function authoritativeRunFor(req:RequestRecord,runs:Run[],actor:string,workspaceId:string){
  if(!actor||!req.baseline_id)return undefined;
  const diffPin=req.diff_sha256||req.report?.diff_sha256||"";
  if(!diffPin)return undefined;
  return runs.find(run=>{
    if(run.workspace_id!==workspaceId||run.requested_by!==actor)return false;
    const spec=(run.spec_snapshot?.execution_spec||{}) as Record<string,unknown>;
    const proposal=(spec.research_proposal||{}) as Record<string,unknown>;
    if(proposal.request_id!==req.id)return false;
    if(spec.workspace_id!==workspaceId||spec.experiment_id!==req.baseline_id)return false;
    return proposal.diff_sha256===diffPin;
  });
}
type EventRecord = {sequence:number;aggregate_id:string;event_type:string;created_at:string;payload:Record<string,unknown>};
const ACTIVE = new Set(["QUEUED","STARTING","RUNNING","CANCEL_REQUESTED","SUBMISSION_UNCERTAIN"]);
// Unknown ask intents. One key is minted per exact canonical body + actor + workspace and dropped
// only after that intent's own observed success; a transport failure, a workspace change or a
// profile switch keeps it. Unknown keys are never evicted: at the bound a *new* distinct intent is
// refused with a retry hint while a known intent still retries. The map lives for the page
// lifetime only, which is not reload continuity.
const ASK_KEYS_PER_TARGET=12, ASK_KEYS_PAGE=24;
const askKeyTarget=(scope:string)=>scope.split("\u0000").slice(0,2).join("\u0000");
// Descriptor fingerprint: any change to the resolved profile, kind, authority or caps advances the
// epoch, so a response dispatched under the previous runtime can never relabel the notice or clear
// a draft the user kept.
function runtimeFingerprint(identity:{mode?:string;runtime?:RuntimeDescriptor|null}|null){
  const runtime=identity?.runtime;
  if(!runtime)return `${identity?.mode||""}|none`;
  return [identity?.mode||"",runtime.profile||"",runtime.kind||"",String(runtime.configured),
    String(runtime.owner_allowed),String(runtime.max_minutes??""),String(runtime.max_repairs??""),
    runtime.unavailable_reason||""].join("|");
}
const EMPTY_CONFIG: Config = {baseline:{},data:{},evaluation:{}};
const objectText = (value:Record<string,unknown>) => JSON.stringify(value,null,2);
const time = (value?:string|null) => value ? new Date(value).toLocaleString([], {dateStyle:"medium",timeStyle:"short"}) : "—";
const accountStateLabel=(value:string,stale=false)=>stale?"Registry needs repair":({NEEDS_IDENTITY_VERIFICATION:"Identity needs verification",IDENTITY_VERIFIED:"Identity verified · launch gated",CREDENTIAL_MISSING:"Credential missing",IDENTITY_RECHECK_REQUIRED:"Identity recheck required",UNCONFIGURED:"Not configured"}[value]||"Needs review");
const prettyJson=(value:unknown)=>JSON.stringify(value??{},null,2);
async function readBoundedText(path:string,limit=500_000,timeoutMs=10_000){
  const controller=new AbortController(),timeout=window.setTimeout(()=>controller.abort(),timeoutMs);
  try{
    const response=await fetch(API+path,{credentials:"include",signal:controller.signal});
    if(!response.ok)throw new Error(`Artifact request failed (${response.status})`);
    if(!response.body)throw new Error("Artifact preview stream is unavailable");
    const reader=response.body.getReader(),chunks:Uint8Array[]=[];let size=0,truncated=false;
    try{while(size<=limit){const {done,value}=await reader.read();if(done)break;const take=Math.min(value.byteLength,Math.max(0,limit-size));if(take){chunks.push(value.slice(0,take));size+=take;}if(take<value.byteLength){truncated=true;await reader.cancel();break;}}}
    finally{reader.releaseLock();}
    const bytes=new Uint8Array(size);let offset=0;for(const chunk of chunks){bytes.set(chunk,offset);offset+=chunk.byteLength;}
    return new TextDecoder().decode(bytes)+(truncated?"\n\n[Preview truncated at the local size limit.]":"");
  }catch(error){if(controller.signal.aborted)throw new Error("Artifact preview timed out after 10 seconds.");throw error;}
  finally{window.clearTimeout(timeout);}
}
function unifiedChange(before:string,after:string){const a=before.split("\n"),b=after.split("\n");let start=0;while(start<a.length&&start<b.length&&a[start]===b[start])start++;let suffix=0;while(suffix<a.length-start&&suffix<b.length-start&&a[a.length-1-suffix]===b[b.length-1-suffix])suffix++;return ["--- previous pinned source","+++ selected pinned source",...a.slice(start,a.length-suffix).map(x=>"-"+x),...b.slice(start,b.length-suffix).map(x=>"+"+x)].join("\n");}

function Metric({label,value}:{label:string;value:React.ReactNode}) { return <div className="metric"><span>{label}</span><strong>{value}</strong></div>; }

/**
 * The recorded approval and launch actors for one request, read from the read-only executions
 * report. It shows only values that report actually carries: an absent actor stays "not recorded"
 * instead of being filled in with the proposal author, who is a different identity and is already
 * shown separately. The read is scoped to this workspace, request and actor and is aborted when the
 * selection moves on, so a late answer can never label another proposal's row.
 */
function RequestExecutionFacts({workspaceId,requestId,actor,runId}:{workspaceId:string;requestId:string;actor:string;runId:string}) {
  const [attempt,setAttempt]=useState<RequestExecutionAttempt|null>(null);
  const [error,setError]=useState("");
  const [loading,setLoading]=useState(true);
  useEffect(()=>{
    if(!workspaceId||!requestId||!actor||!runId){setAttempt(null);setError("");setLoading(false);return;}
    let alive=true;const controller=new AbortController();
    setLoading(true);setError("");setAttempt(null);
    requestExecutions(workspaceId,requestId,{signal:controller.signal})
      .then(report=>{
        if(!alive)return;
        const attempts=Array.isArray(report?.attempts)?report.attempts:[];
        // Only the attempt for THIS run is ever labelled. Falling back to the newest attempt on
        // another page would print a different run's approver beside this run, so an attempt that is
        // not on the page stays unrecorded here and the row says so instead.
        setAttempt(attempts.find(item=>item.run_id===runId)||null);
        setLoading(false);
      })
      .catch(reason=>{if(alive){setError((reason as Error).message);setLoading(false);}});
    return()=>{alive=false;controller.abort();};
  },[workspaceId,requestId,actor,runId]);
  if(error)return <small className="muted" role="status">Recorded approval facts could not be read: {error}</small>;
  if(loading)return <small className="muted" role="status">Reading the recorded approval facts…</small>;
  if(!attempt)return <small className="muted" role="status">No attempt recorded from this request is visible yet, so no approval or launch actor is recorded for it.</small>;
  return <small className="muted" role="status">Approved by {attempt.approved_by||"not recorded"} · launched by {attempt.launched_by||"not recorded"} · attempt {attempt.status}{attempt.measured?" · measured score":""}</small>;
}

export default function App() {
  const [identity,setIdentity]=useState<Identity|null>(null),[workspaces,setWorkspaces]=useState<Workspace[]>([]),[workspaceId,setWorkspaceId]=useState("");
  const [experiments,setExperiments]=useState<Experiment[]>([]),[runs,setRuns]=useState<Run[]>([]),[requests,setRequests]=useState<RequestRecord[]>([]);
  const [accounts,setAccounts]=useState<KaggleAccount[]>([]),[refreshJobs,setRefreshJobs]=useState<Record<string,AccountRefreshJob>>({});
  const [globalCaps,setGlobalCaps]=useState<MeCapabilities>(NO_GLOBAL_CAPS),[scoped,setScoped]=useState<WorkspaceAccountsPayload|null>(null);
  const [launchProvider,setLaunchProvider]=useState<"local"|"kaggle"|"">("local"),[launchAccountRef,setLaunchAccountRef]=useState("");
  const [scopedLoading,setScopedLoading]=useState(false),[scopedError,setScopedError]=useState("");
  const scopedPending=useRef(new Map<string,Promise<WorkspaceAccountsPayload>>()),scopedLastGood=useRef<WorkspaceAccountsPayload|null>(null);
  const [accountBusy,setAccountBusy]=useState<Record<string,boolean>>({}),[accountError,setAccountError]=useState(""),[discoveryError,setDiscoveryError]=useState("");
  const accountPoll=useRef(false),accountViewGeneration=useRef(0);
  const globalCapsRef=useRef<MeCapabilities>(NO_GLOBAL_CAPS);globalCapsRef.current=globalCaps;
  const [section,setSection]=useState<Section>("Experiments"),[config,setConfig]=useState<Config>(EMPTY_CONFIG),[draftConfig,setDraftConfig]=useState<Config>(EMPTY_CONFIG);
  const [resourceText,setResourceText]=useState({baseline:"{}",data:"{}",evaluation:"{}"});
  const [resourceTab,setResourceTab]=useState<"overview"|"baseline"|"data"|"evaluation">("overview"),[resourceDirty,setResourceDirty]=useState(false);
  const [selectedRun,setSelectedRun]=useState(""),[logs,setLogs]=useState<LogPage["items"]>([]),[artifacts,setArtifacts]=useState<Artifact[]>([]),[comments,setComments]=useState<Array<{body:string;author_id:string;created_at:string}>>([]),[logCursor,setLogCursor]=useState(0),[logsOpen,setLogsOpen]=useState(false),[logGap,setLogGap]=useState<number|null>(null);
  const [timeline,setTimeline]=useState<EventRecord[]>([]),[artifactPreview,setArtifactPreview]=useState<{name:string;text:string}|null>(null),[runSearch,setRunSearch]=useState(""),[commentDraft,setCommentDraft]=useState("");
  const [compareOpen,setCompareOpen]=useState(false),[sourceDiff,setSourceDiff]=useState("");
  const [comparisonVerdict,setComparisonVerdict]=useState<Record<string,unknown>|null>(null);
  const [comparisonRunId,setComparisonRunId]=useState("");
  const [previewPendingId,setPreviewPendingId]=useState<string|null>(null),[diffPending,setDiffPending]=useState(false);
  const [theme,setTheme]=useState<"dark"|"light">("dark"),[busy,setBusy]=useState(false),[error,setError]=useState(""),[notice,setNotice]=useState("");
  const [lastUpdated,setLastUpdated]=useState<number|null>(null),[connected,setConnected]=useState(false);
  // A descriptor read that failed withdraws shared use entirely: a stale identity that still carries
  // a configured descriptor is never treated as authority to spend the coordinator's runtime.
  const [identityFailed,setIdentityFailed]=useState(false);
  const [wsName,setWsName]=useState(""),[wsSlug,setWsSlug]=useState(""),[expName,setExpName]=useState(""),[expObjective,setExpObjective]=useState(""),[recipe,setRecipe]=useState("training.linear_synthetic"),[notebookType,setNotebookType]=useState<"TRAINING"|"ETC">("TRAINING"),[taskSubtype,setTaskSubtype]=useState("Training"),[steps,setSteps]=useState(40),[preflight,setPreflight]=useState(true);
  const [ask,setAsk]=useState(""),[askType,setAskType]=useState("TRAINING"),[askMinutes,setAskMinutes]=useState(5),[note,setNote]=useState("");
  const launchKeys=useRef(new Map<string,string>());
  // Unknown ask intents, keyed by the whole submitted body plus the actor and workspace that would
  // spend it (the scope string in submitAsk). Never evicted; bounded per target and per page.
  const askKeys=useRef(new Map<string,string>());
  const [askKeyRefusal,setAskKeyRefusal]=useState("");
  // The next save's runtime choice. The neutral save stays available to every writer; the
  // coordinator agent can only be chosen when the descriptor resolved one and this actor is the
  // machine owner, so a member never posts the shared profile and never earns a 403 for it.
  const [askRuntimeChoice,setAskRuntimeChoice]=useState<"save"|"shared"|"member">("save");
  // True once the user typed a budget themselves: the descriptor may clamp an untouched default
  // down to the real cap, but it never rewrites a number someone entered.
  const askMinutesTouched=useRef(false);
  // Dispatch fence. Two independent things advance the same epoch, because a held response is only
  // still meaningful when *both* are unchanged:
  //   1. the descriptor fingerprint (a runtime switch on the coordinator), and
  //   2. the effective request selection the user made -- the Save/Shared choice, the task kind and
  //      the budget, i.e. everything that decides what a submitted body means.
  // A submit captures the epoch before its await; the response may still add its own row, but only a
  // response whose epoch, actor and workspace all still match may clear the draft or write a notice.
  // Changing the selection away and back therefore keeps the draft too: the epoch moved twice.
  const runtimeFingerprintRef=useRef("");
  const runtimeEpochRef=useRef(0);
  // The selection and the body are part of the dispatch identity, so any change to them is fenced
  // synchronously, before React can render and before another response can land.
  const selectionChanged=()=>{runtimeEpochRef.current+=1;};
  // Identity read epoch: only the newest /v1/me may publish an identity, descriptor or actor.
  const identityRequestRef=useRef(0);
  // Synchronous per-intent guards. A guard is set before the awaited call, so a double click or
  // a same-frame concurrent caller is refused before React re-renders and cannot open two intents.
  const askIntentRef=useRef(false);
  // Which flow currently owns the shared busy flag. A late completion only clears the busy state it
  // took: it can never release a state a newer flow is holding.
  const busyOwnerRef=useRef(0);
  const approvalIntentRef=useRef(new Set<string>());
  const [approvals,setApprovals]=useState<Record<string,ApprovalRecord>>(()=>{
    // Hydrate from the persisted store before the first render, so a reload reconciles the run the
    // server already accepted instead of offering a fresh approval for it.
    const store=readApprovalStore();
    return store?store.records:{};
  });
  // The ref above is the correctness guard; this mirrors it only so the button can render its
  // in-flight state. A ref alone would not re-render.
  const [approving,setApproving]=useState<Record<string,boolean>>({});
  // The launch target chosen beside ONE proposal. Keyed by the same scope id as the approval
  // record, so switching workspace or actor can never move a selection onto another proposal.
  const [targetChoices,setTargetChoices]=useState<Record<string,{provider:"local"|"kaggle";accountRef:string;accelerator:string}>>({});
  // One account's custom-Kaggle allowance, read through the owner-only status endpoint and keyed by
  // the exact workspace, actor and account it was read for. A readiness value is therefore never
  // reused for another workspace, actor or account, and an aborted read publishes nothing.
  const [kaggleReadiness,setKaggleReadiness]=useState<Record<string,{status:CustomKaggleStatus|null;error:string}>>({});
  const [kaggleReadNonce,setKaggleReadNonce]=useState(0);
  const kaggleReadGeneration=useRef(0);
  // Settlement is filed under the exact scope that produced it, so a held response for workspace
  // A can only ever surface on A's own row when the user returns to it.
  const [settlements,setSettlements]=useState<Record<string,{kind:"ok"|"error";text:string}>>({});
  // Unreadable storage starts closed: no approval may be sent while the key that would make it
  // idempotent cannot be read or written.
  const [approvalStoreWritable,setApprovalStoreWritable]=useState(()=>readApprovalStore()!==null);
  // A monotonic scope generation. It advances *synchronously* at the moment the selected workspace
  // or the signed-in actor changes, never from a later effect: the generation is captured before an
  // await and compared when the response lands, so a bump that only happened after the next render
  // would let a response held across A -> B (or A -> B -> A) still match the generation that is
  // current when it arrives.
  const scopeGenRef=useRef(0);
  // The latest signed-in actor, readable from an async continuation. Comparing the `identity`
  // captured in a closure against another value captured in the same closure can never detect a
  // change: both are frozen at call time.
  const actorRef=useRef("");
  actorRef.current=identity?.id||"";
  // True only while the exact scope that dispatched a call is still the one on screen.
  const scopeCurrent=(workspace:string,actor:string,gen:number)=>scopeGenRef.current===gen&&actorRef.current===actor&&workspaceRef.current===workspace;
  const setScopeActor=(id:string)=>{if(actorRef.current!==id){actorRef.current=id;scopeGenRef.current+=1;}};
  const resourceDirtyRef=useRef(false);
  const active=runs.filter(run=>ACTIVE.has(run.status)),history=runs.filter(run=>!ACTIVE.has(run.status));
  const selected=useMemo(()=>runs.find(run=>run.id===selectedRun),[runs,selectedRun]);
  const selectedSpec=(selected?.spec_snapshot?.execution_spec||{}) as Record<string,unknown>;
  const selectedIsEtc=Boolean((selectedSpec.notebook_type&&selectedSpec.notebook_type!=="TRAINING")||(selectedSpec.task_subtype&&selectedSpec.task_subtype!=="Training"));
  const comparisonCandidates=selected?runs.filter(run=>run.id!==selected.id&&run.status==="SUCCEEDED").sort((a,b)=>b.created_at.localeCompare(a.created_at)):[];
  const comparePeer=comparisonCandidates.find(run=>run.id===comparisonRunId)||comparisonCandidates.find(run=>run.experiment_id===selected?.experiment_id)||comparisonCandidates[0];
  const selectionRef=useRef({workspaceId,selectedRun,comparisonId:comparePeer?.id||""});selectionRef.current={workspaceId,selectedRun,comparisonId:comparePeer?.id||""};
  const previewRequestRef=useRef(0),diffRequestRef=useRef(0);
  const comparable=Boolean(comparisonVerdict?.comparable);
  const metricHistory=selected?.primary_metric_name?timeline.flatMap(event=>{const values=event.payload.metrics as Record<string,unknown>|undefined;const value=values?.[selected.primary_metric_name!];return typeof value==="number"&&Number.isFinite(value)?[value]:[]}):[];
  const latestMeasurement=timeline.filter(event=>event.event_type==="run.observed"&&typeof event.payload.observed_at==="string").at(-1)?.payload.observed_at as string|undefined;
  const measurementAge=latestMeasurement?Math.max(0,Math.floor((Date.now()-new Date(latestMeasurement).getTime())/1000)):null;
  const visibleArtifacts=artifacts.filter(item=>!new Set(["bundle","manifest","harness","source-module","dependency-lock","bundle-file"]).has(item.kind));
  const technicalArtifacts=artifacts.filter(item=>!visibleArtifacts.includes(item));
  const filteredRuns=[...active,...history].filter(run=>`${run.id} ${run.status} ${experiments.find(e=>e.id===run.experiment_id)?.name||""}`.toLowerCase().includes(runSearch.toLowerCase()));
  const workspaceRef=useRef(workspaceId);workspaceRef.current=workspaceId;const logCursorRef=useRef(logCursor);logCursorRef.current=logCursor;const timelineCursorRef=useRef(0);
  const chosenWorkspace=workspaces.find(workspace=>workspace.id===workspaceId);
  const label=chosenWorkspace?.name || "Select workspace";
  const actor=identity?.id||"";
  const base=workspacePath(workspaceId);
  const scopedCaps=scoped?.capabilities;
  const machineOwner=globalCaps.can_admin_accounts;
  const canAdminIntegrations=Boolean(scopedCaps?.can_admin_integrations);
  const canRunLocal=Boolean(scopedCaps?.can_run_local),canWriteWorkload=Boolean(scopedCaps?.can_edit_workload),canCancelOwn=Boolean(scopedCaps?.can_cancel_own_run);
  // Every workspace write is gated on the scoped read for the *selected* workspace. There is no
  // global-owner fallback: while the scoped read is missing or failing, writes stay disabled.
  const canLaunchKaggle=Boolean(scopedCaps?.can_launch_kaggle);
  // The coordinator's one resolved runtime, exactly as /v1/me reports it. Presence of this object is
  // what makes an "agent" control offerable; a missing descriptor stays a clear retry hint.
  const runtime=identity?.runtime??null;
  // Fail closed on every axis: the read must have succeeded, the descriptor must name a resolved
  // local-cli profile, the enforced policy caps must be well formed (positive whole minutes,
  // nonnegative whole repairs) and the owner flag must be a real Boolean. A missing or malformed
  // descriptor -- including one whose caps are null, fractional, negative or the wrong type -- offers
  // no shared runtime at all: there is no vendor-use fallback and no client-invented policy. A
  // neutral save stays available and the server keeps enforcing its own cap.
  const runtimeKnown=runtime!==null&&!identityFailed;
  const runtimeCapsValid=runtimeKnown&&Number.isInteger(runtime!.max_minutes)
    &&(runtime!.max_minutes as number)>0&&Number.isInteger(runtime!.max_repairs)
    &&(runtime!.max_repairs as number)>=0;
  const runtimeConfigured=runtimeKnown&&runtime!.configured===true&&runtime!.kind==="cli"
    &&typeof runtime!.profile==="string"&&runtime!.profile.length>0&&runtimeCapsValid
    &&typeof runtime!.owner_allowed==="boolean";
  const runtimeUsable=runtimeConfigured&&runtime!.owner_allowed===true;
  const sharedAgent=runtimeUsable&&askRuntimeChoice==="shared";
  // The member-local profile is served by the member's OWN connector, so it is offered only when
  // the coordinator says that profile is enabled. It is read from the top-level field the coordinator
  // actually returns on /v1/me (sibling of capabilities), which is where that decision lives.
  const memberCliEnabled=identity?.member_cli_enabled===true;
  const memberAgent=memberCliEnabled&&askRuntimeChoice==="member";
  // The budget maximum is the descriptor's real cap whenever that cap is well formed, even for an
  // actor who may not use the shared runtime: the policy applies to every save in this workspace.
  const runtimeCap=runtimeCapsValid?runtime!.max_minutes as number:null;
  // Saving a request is a workspace write: the server admits owners and members and refuses viewers.
  // The role comes from the server's own workspace projection, never from a client-side guess.
  const canWriteRequest=chosenWorkspace?.role==="owner"||chosenWorkspace?.role==="member";
  const askCapExceeded=runtimeCap!==null&&Number.isInteger(askMinutes)&&askMinutes>runtimeCap;
  // Minutes are whole minutes: a fractional entry is refused instead of being rounded for the user.
  const askMinutesValid=Number.isInteger(askMinutes)&&askMinutes>=1&&!askCapExceeded;
  // Why Submit is off, stated on the control instead of only after a click. Every listed reason is a
  // fact this page already holds: the role the server reported, whether the coordinator says the
  // member connector is enabled, and whether the resolved descriptor is usable by this actor. The
  // chosen agent is never silently switched to a neutral save to make the button light up.
  const askBlockedReason=!canWriteRequest?"Your workspace role is read-only, so a request cannot be saved here."
    :askRuntimeChoice==="member"&&!memberCliEnabled?"The member-local profile is not enabled on this coordinator, so this request cannot use your own machine. Choose another agent or save the request only."
    :askRuntimeChoice==="shared"&&!runtimeUsable?"The coordinator agent is not usable right now, so it cannot be selected. Choose another agent or save the request only."
    :!askMinutesValid?`Choose a whole number of minutes from 1 to ${runtimeCap ?? 120}.`
    :"";
  // Static, descriptor-derived wording. Never a live probe, a path or an environment name.
  const askHint=memberAgent?"Runs on your own machine through your member connector; if it is not running, the request waits for you."
    :!runtimeKnown?"Saves only · the coordinator runtime descriptor could not be read; refresh to retry."
    :sharedAgent?`Uses ${runtime!.profile} · propose only · 0 repairs`
    :runtimeConfigured?(runtime!.owner_allowed?"Saves only · the coordinator agent stays available for the owner."
      :"Saves only · using the coordinator agent is coordinator-owner only here.")
    :runtime!.configured?"Saves only · the coordinator runtime descriptor is not usable; refresh to retry."
    :runtime!.unavailable_reason==="not_resolved"?"Saves only · a profile is enabled but no executable resolved on the coordinator."
    :"Saves only · no local agent profile is enabled by the coordinator.";
  const anyScopedReady=Boolean(scoped?.accounts.some(row=>row.launch_ready));
  const allowedProviders=[...(canRunLocal?["local" as const]:[]),...(canLaunchKaggle?["kaggle" as const]:[])];
  // One normalized launch list: the coordinator may use any verified, locally ready account;
  // a member or viewer only ever sees the granted accounts this workspace reports as ready.
  const launchCandidates=!canLaunchKaggle?[]
    :machineOwner
    ? accounts.filter(a=>a.identity_verified&&a.capabilities?.remote_execution==="AVAILABLE").map(a=>({ref:a.account_ref,label:`${a.alias}${a.username?` · ${a.username}`:""}`,granted:Boolean(scoped?.accounts.some(r=>r.account_ref===a.account_ref&&r.launch_ready))}))
    : (scoped?.accounts||[]).filter(r=>r.launch_ready&&r.capabilities.includes("launch.kaggle")).map(r=>({ref:r.account_ref,label:`${r.alias||r.username||r.account_ref}${r.username?` · ${r.username}`:""}`,granted:true}));
  const chosenLaunch=launchCandidates.find(candidate=>candidate.ref===launchAccountRef)||null;
  // The accounts one proposal approval may spend: this workspace's own authorized rows that are
  // identity-verified. Deliberately NOT filtered on a G1 launch-ready flag, because a proposal
  // approved onto a custom Kaggle allowance is gated by that account's own allowance status, which
  // is read per account below. Only the workspace-scoped read feeds this, so a member and the
  // coordinator owner see exactly the accounts this workspace actually authorized.
  const authorizedKaggleAccounts=(scoped?.accounts||[])
    .filter(row=>row.provider==="kaggle"&&row.identity_verified)
    .map(row=>({ref:row.account_ref,label:`${row.alias||row.username||row.account_ref}${row.alias&&row.username?` · ${row.username}`:""}`}));
  const authorizedKaggleKey=authorizedKaggleAccounts.map(item=>item.ref).join(",");
  const authorizedKaggleRefs=useRef<string[]>([]);authorizedKaggleRefs.current=authorizedKaggleAccounts.map(item=>item.ref);
  const grantCandidates=machineOwner?accounts.filter(a=>a.identity_verified&&!scoped?.accounts.some(row=>row.account_ref===a.account_ref)).map(a=>({account_ref:a.account_ref,label:`${a.alias}${a.username?` · ${a.username}`:""}`})):[];
  const refreshInFlight=useRef(new Set<string>());
  // One dedicated single flight for the global bootstrap read, separate from the mutation busy state:
  // a duplicate caller awaits the request already in flight instead of opening a second /v1/me or
  // /v1/workspaces. Nothing here is a timer or a background loop.
  const globalRefreshInFlight=useRef<Promise<void>|null>(null);
  const [globalRefreshing,setGlobalRefreshing]=useState(false);

  const refresh=useCallback(async(id=workspaceRef.current,gen=scopeGenRef.current)=>{
    if(!id||refreshInFlight.current.has(id))return;
    refreshInFlight.current.add(id);
    try {
    const [e,r,q,c]=await Promise.all([
      request<Experiment[]>(`${workspacePath(id)}/experiments`),request<Run[]>(`${workspacePath(id)}/runs?limit=500`),
      request<RequestRecord[]>(`${workspacePath(id)}/requests?limit=50`),request<Config>(`${workspacePath(id)}/config`),
    ]);
    if(id!==workspaceRef.current)return;
    // The generation is always pinned before the await (default: the one that is current now), so a
    // read that began before a workspace or identity change can never publish into the scope that
    // is on screen when it lands -- including A -> B -> A, where the workspace id matches again but
    // the generation does not.
    if(gen!==scopeGenRef.current)return;
    const next={...EMPTY_CONFIG,...c};setExperiments(e);setRuns(r);setRequests(q);setConfig(next);
    if(!resourceDirtyRef.current){setDraftConfig(next);setResourceText({baseline:objectText(next.baseline),data:objectText(next.data),evaluation:objectText(next.evaluation)});}
    setConnected(true);setLastUpdated(Date.now());
    } finally {refreshInFlight.current.delete(id);}
  },[]);
  const refreshAccounts=useCallback(async()=>{
    if(accountPoll.current)return;
    accountPoll.current=true;
    const generation=accountViewGeneration.current;
    if(!globalCapsRef.current.can_admin_accounts){
      // Global inventory, discovery and refresh endpoints are coordinator-only. Members and
      // viewers never request them; their scoped workspace read is the only account source.
      setAccounts([]);setRefreshJobs({});setAccountBusy({});setDiscoveryError("");accountPoll.current=false;return;
    }
    try{const [rows,status,jobs]=await Promise.all([request<KaggleAccount[]>("/v1/accounts"),request<{state:string;error:string|null}>("/v1/accounts/discovery"),request<AccountRefreshJob[]>("/v1/accounts/refresh?limit=50")]);if(generation===accountViewGeneration.current){setAccounts(rows);setDiscoveryError(status.error||"");const latest:Record<string,AccountRefreshJob>={};for(const job of jobs){if(!latest[job.account_ref])latest[job.account_ref]=job;}setRefreshJobs(latest);setAccountBusy(Object.fromEntries(Object.values(latest).filter(job=>job.state==="pending"||job.state==="running").map(job=>[job.account_ref,true])));}}
    finally{accountPoll.current=false;}
  },[]);
  async function refreshCachedAccounts(){try{setAccountError("");await refreshAccounts();}catch(e){setAccountError((e as Error).message);}}
  const scopedGeneration=useRef(0);
  // Single source of the scoped read. At most one HTTP request per workspace is in flight: a second
  // caller awaits the same promise instead of opening a parallel request, and any response that
  // arrives after the user switched workspace is dropped by scope, so it can never repaint another
  // workspace's accounts, capabilities or launch options.
  const loadScoped=useCallback(async(scope:string,options:{fresh?:boolean}={})=>{
    if(!scope||scope!==workspaceRef.current)return;
    const token=scopedGeneration.current;                    // pinned before any await
    let pending=scopedPending.current.get(scope);
    if(pending&&options.fresh){
      // A read that started before a write cannot be the authoritative post-write snapshot: wait for
      // it, then take exactly one new read. Nothing overlaps because the old one is settled first.
      try{await pending;}catch{/* the pre-write read is not authoritative */}
      // The workspace may have changed while that read was in flight: then issue no new request, show
      // no busy state and publish nothing, so a late completion cannot touch the new workspace.
      if(token!==scopedGeneration.current||scope!==workspaceRef.current)return;
      const newer=scopedPending.current.get(scope);
      if(newer===pending)scopedPending.current.delete(scope);
      pending=newer===pending?undefined:newer;
    }
    if(!pending){
      const created=request<WorkspaceAccountsPayload>(`${workspacePath(scope)}/accounts`);
      scopedPending.current.set(scope,created);
      void created.catch(()=>{}).finally(()=>{if(scopedPending.current.get(scope)===created)scopedPending.current.delete(scope);});
      pending=created;
    }
    setScopedLoading(true);
    try{
      const next=await pending;
      if(token!==scopedGeneration.current||scope!==workspaceRef.current)return;
      setScoped(next);setScopedError("");scopedLastGood.current=next;
    }catch(e){
      if(token!==scopedGeneration.current||scope!==workspaceRef.current)return;
      // Fail closed: capabilities disappear with the failed read, so no stale grant can enable a
      // write. The last successful read stays visible as clearly-flagged, read-only information.
      setScoped(null);setScopedError((e as Error).message);
    }finally{
      if(scope===workspaceRef.current&&token===scopedGeneration.current)setScopedLoading(false);
    }
  },[]);
  useEffect(()=>{
    scopedGeneration.current++;
    setScoped(null);setScopedError("");setScopedLoading(Boolean(workspaceId));
    if(!workspaceId)return;
    const scope=workspaceId;
    const poll=()=>{if(document.visibilityState==="visible")void loadScoped(scope);};
    poll();const timer=window.setInterval(poll,10000);
    return()=>{window.clearInterval(timer);scopedGeneration.current++;};
  },[workspaceId,loadScoped]);
  const refreshScoped=useCallback(()=>loadScoped(workspaceRef.current),[]);
  const clearScopedError=useCallback(()=>setScopedError(""),[]);
  // One bounded read per workspace-authorized verified Kaggle account. The value is stored under
  // the exact workspace, actor and account it was read for, so a response held across a workspace or
  // actor change is stored under the old key and can never be read as the new scope's readiness. A
  // refusal is remembered as a refusal: an unreadable allowance is never treated as ready.
  useEffect(()=>{
    if(!workspaceId||!actor||!canLaunchKaggle||!authorizedKaggleKey)return;
    let alive=true;
    const generation=++kaggleReadGeneration.current;
    const controller=new AbortController();
    const scope=workspaceId,who=actor,refs=[...authorizedKaggleRefs.current];
    void (async()=>{
      const entries=await Promise.all(refs.map(async ref=>{
        const key=`${scope}\u0000${who}\u0000${ref}`;
        try{
          const status=await kaggleCustomStatus(ref,controller.signal);
          return [key,{status,error:""}] as const;
        }catch(reason){
          return [key,{status:null,error:(reason as Error).message}] as const;
        }
      }));
      if(!alive||generation!==kaggleReadGeneration.current)return;
      setKaggleReadiness(old=>({...old,...Object.fromEntries(entries)}));
    })();
    return()=>{alive=false;controller.abort();};
  },[workspaceId,actor,canLaunchKaggle,authorizedKaggleKey,kaggleReadNonce]);
  // A mutation pins its workspace and generation *before* the request: a completion that arrives
  // after the user switched away publishes nothing, so it can never paint another workspace's
  // notice, error or capability state, and it can never make that workspace look writable.
  const mutateScoped=useCallback(async(scope:string,generation:number,work:()=>Promise<unknown>)=>{
    try{
      await work();
      if(scope!==workspaceRef.current||generation!==scopedGeneration.current)return false;
      await loadScoped(scope,{fresh:true});          // authoritative post-write read
      return true;
    }catch(e){
      if(scope===workspaceRef.current&&generation===scopedGeneration.current)
        setScopedError((e as Error).message);
      throw e;
    }
  },[loadScoped]);
  const grantScopedAccount=useCallback((accountRef:string)=>{
    const scope=workspaceRef.current,generation=scopedGeneration.current;
    return mutateScoped(scope,generation,()=>grantWorkspaceAccount(scope,accountRef));
  },[mutateScoped]);
  const revokeScopedAccount=useCallback((accountRef:string)=>{
    const scope=workspaceRef.current,generation=scopedGeneration.current;
    return mutateScoped(scope,generation,()=>revokeWorkspaceAccount(scope,accountRef));
  },[mutateScoped]);
  useEffect(()=>{
    // A provider the current scope does not authorize is never left selected: switching to a
    // workspace where only Kaggle is allowed selects Kaggle, and where nothing is allowed the
    // control carries an explicit disabled "no provider authorized" selection.
    if(!allowedProviders.length){if(launchProvider!=="")setLaunchProvider("");return;}
    if(canRunLocal&&!canLaunchKaggle){if(launchProvider!=="local")setLaunchProvider("local");return;}
    if(!canRunLocal&&canLaunchKaggle){if(launchProvider!=="kaggle")setLaunchProvider("kaggle");return;}
    if(launchProvider==="")setLaunchProvider("local");
  },[allowedProviders.length,canRunLocal,canLaunchKaggle,launchProvider]);
  useEffect(()=>{
    if(section!=="Resources")return;let alive=true;const generation=++accountViewGeneration.current;
    const poll=()=>{if(document.visibilityState==="visible")void refreshAccounts().catch(e=>{if(alive)setAccountError((e as Error).message);});};
    poll();const interval=Object.values(refreshJobs).some(job=>job.state==="pending"||job.state==="running")?1000:10000;const timer=window.setInterval(poll,interval);
    return()=>{alive=false;if(accountViewGeneration.current===generation)accountViewGeneration.current++;window.clearInterval(timer);};
  },[section,refreshAccounts,Object.values(refreshJobs).some(job=>job.state==="pending"||job.state==="running")]);
  async function requestAccountRefresh(accountRef:string){
    if(accountBusy[accountRef])return;setAccountBusy(current=>({...current,[accountRef]:true}));setAccountError("");
    try{
      const queued=await request<AccountRefreshJob>("/v1/accounts/refresh",{method:"POST",body:JSON.stringify({account_ref:accountRef})});
      setRefreshJobs(old=>({...old,[accountRef]:queued}));
      await refreshAccounts();
    }catch(e){setAccountError((e as Error).message);}
    finally{setAccountBusy(current=>({...current,[accountRef]:false}));}
  }

  const refreshAll=useCallback(()=>{
    if(globalRefreshInFlight.current)return globalRefreshInFlight.current;
    setGlobalRefreshing(true);setError("");
    const run=(async()=>{
      let identityRead=false;
      try{
        // Every identity read takes an epoch before its await. The single global refresh already
        // makes an overlapping /v1/me unlikely; this makes a late one harmless rather than relying
        // on that: only the newest read may publish an identity, descriptor, actor or csrf token.
        const identityRequest=++identityRequestRef.current;
        const who=await request<Identity>("/v1/me");
        if(identityRequest!==identityRequestRef.current)return;
        identityRead=true;setIdentityFailed(false);setScopeActor(who.id||"");
        // The runtime decision is fenced before it is published: when its fingerprint changed the
        // epoch advances first, so every response still in flight for the previous runtime is
        // already stale.
        const fingerprint=runtimeFingerprint(who);
        if(fingerprint!==runtimeFingerprintRef.current){runtimeFingerprintRef.current=fingerprint;runtimeEpochRef.current+=1;}
        setCSRF(who.csrf_token);setIdentity(who);setGlobalCaps(who.capabilities??NO_GLOBAL_CAPS);
        const list=await request<Workspace[]>("/v1/workspaces");setWorkspaces(list);
        // Identity and the workspace list both answered, so this coordinator is reachable even when it
        // has no workspace yet: an empty list is healthy, never "Offline" or "API unavailable".
        setConnected(true);setLastUpdated(Date.now());
        // The selection is read *after* the await: a workspace the user picked while the list was in
        // flight stays selected, and the first entry is only the fallback when nothing valid is left.
        const current=workspaceRef.current,next=list.some(w=>w.id===current)?current:(list[0]?.id||"");
        if(next!==workspaceRef.current)selectWorkspace(next);
        if(next)await refresh(next);     // a scoped read failure still fails this shell closed below
      }catch(e){
        // A failed descriptor read is a real state of its own: shared use is withdrawn until a read
        // succeeds again, even though the previous identity object is still in hand. Withdrawing that
        // authority is a dispatch-relevant change, so it advances the same epoch the selection uses,
        // synchronously and before the held request can answer: a save in flight across it may no
        // longer clear the draft or announce the withdrawn profile. The epoch only ever grows, so a
        // later successful read cannot rewind it and validate that stale response retroactively.
        if(!identityRead){setIdentityFailed(true);selectionChanged();}
        setConnected(false);setGlobalCaps(NO_GLOBAL_CAPS);setError((e as Error).message);}
    })().finally(()=>{globalRefreshInFlight.current=null;setGlobalRefreshing(false);});
    globalRefreshInFlight.current=run;
    return run;
  },[refresh]);
  useEffect(()=>{void refreshAll();},[]);
  function selectWorkspace(id:string){
    // Choosing the workspace that is already current is a no-op. Continuing would clear the
    // scoped read and bump the generation, but the loader effect is keyed on the workspace value,
    // so an unchanged value cannot re-run it: the capabilities that authorize a local launch
    // would be dropped and never restored. A real change still resets everything below.
    if(id===workspaceRef.current)return;
    // The generation advances with the change itself, before the reset below and before any request
    // can be dispatched for the new selection, so a response still in flight for the previous
    // workspace is refused the moment it lands.
    scopeGenRef.current+=1;
    workspaceRef.current=id;scopedGeneration.current++;setScoped(null);resourceDirtyRef.current=false;setResourceDirty(false);setWorkspaceId(id);setExperiments([]);setRuns([]);setRequests([]);setConfig(EMPTY_CONFIG);setDraftConfig(EMPTY_CONFIG);setResourceText({baseline:"{}",data:"{}",evaluation:"{}"});setSelectedRun("");setLogs([]);setLogGap(null);setArtifacts([]);setComments([]);setTimeline([]);setLogCursor(0);logCursorRef.current=0;timelineCursorRef.current=0;}
  useEffect(()=>{resourceDirtyRef.current=false;setResourceDirty(false);setSelectedRun("");setLaunchAccountRef("");setLogs([]);setLogGap(null);setArtifacts([]);setComments([]);setLogCursor(0);logCursorRef.current=0;timelineCursorRef.current=0;},[workspaceId]);
  // The coordinator's real cap is the input's maximum. Only an untouched default is clamped down
  // when the descriptor arrives; a number the user typed stays exactly as typed with an inline
  // over-cap message instead of being silently rewritten.
  useEffect(()=>{if(runtimeCap!==null&&!askMinutesTouched.current)setAskMinutes(old=>Math.max(1,Math.min(old,runtimeCap)));},[runtimeCap]);
  useEffect(()=>{
    if(!workspaceId)return;let alive=true;
    const poll=()=>{if(document.visibilityState==="visible")void refresh(workspaceId).catch(e=>{if(alive){setConnected(false);setError((e as Error).message);}});};
    poll();const id=window.setInterval(poll,active.length?3000:10000);
    return()=>{alive=false;window.clearInterval(id);};
  },[workspaceId,active.length,refresh]);
  useEffect(()=>{
    previewRequestRef.current++;setPreviewPendingId(null);setArtifactPreview(null);
    if(!workspaceId||!selectedRun)return;let alive=true,polling=false;logCursorRef.current=0;timelineCursorRef.current=0;setLogs([]);setLogGap(null);setLogCursor(0);setArtifacts([]);setComments([]);setTimeline([]);setLogsOpen(false);
    const poll=async()=>{if(document.visibilityState!=="visible"||polling)return;polling=true;try{
      const after=logCursorRef.current,eventAfter=timelineCursorRef.current;const [page,files,notes,events]=await Promise.all([request<LogPage>(`${base}/runs/${selectedRun}/logs?after=${after}&limit=500`),request<Artifact[]>(`${base}/runs/${selectedRun}/artifacts`),request<typeof comments>(`${base}/runs/${selectedRun}/comments`),request<EventRecord[]>(`${base}/events?aggregate_id=${encodeURIComponent(selectedRun)}&after_sequence=${eventAfter}&limit=200`)]);
      if(!alive)return;setLogs(old=>[...old,...page.items].slice(-500));if(page.gap)setLogGap(page.retained_from||null);setLogCursor(page.next_cursor);setArtifacts(files);setComments(notes);if(events.length){timelineCursorRef.current=events[events.length-1].sequence;setTimeline(old=>[...old,...events].slice(-500));}setConnected(true);setLastUpdated(Date.now());
    }catch(e){if(alive){setConnected(false);setError((e as Error).message);}}finally{polling=false;}};
    void poll();const timer=window.setInterval(()=>void poll(),3000);
    return()=>{alive=false;window.clearInterval(timer);};
  },[workspaceId,selectedRun,base]);
  useEffect(()=>()=>{previewRequestRef.current++;diffRequestRef.current++;},[]);
  useEffect(()=>{setComparisonRunId("");setComparisonVerdict(null);setSourceDiff("");setCompareOpen(false);},[selected?.id]);
  useEffect(()=>{
    let alive=true;diffRequestRef.current++;setDiffPending(false);setComparisonVerdict(null);setSourceDiff("");setCompareOpen(false);
    if(!selected||!comparePeer)return ()=>{alive=false;};
    request<Record<string,unknown>>(`${workspacePath(workspaceId)}/runs/${comparePeer.id}/compare/${selected.id}`).then(value=>{if(alive)setComparisonVerdict(value);}).catch(()=>{if(alive)setComparisonVerdict({comparable:false,reason:"Comparison contract could not be loaded"});});
    return()=>{alive=false;};
  },[workspaceId,selected?.id,comparePeer?.id]);

  async function action(work:()=>Promise<unknown>,success?:string){if(busy)return;const token=++busyOwnerRef.current;setBusy(true);setError("");setNotice("");try{await work();if(success)setNotice(success);await refresh();}catch(e){setError((e as Error).message);}finally{if(busyOwnerRef.current===token)setBusy(false);}}
  async function createWorkspace(e:FormEvent){e.preventDefault();if(!globalCaps.can_create_workspace){setError("Only the configured coordinator owner can create workspaces in this mode.");return;}await action(async()=>{const ws=await request<Workspace>("/v1/workspaces",{method:"POST",body:JSON.stringify({name:wsName,slug:wsSlug})});setWorkspaces(old=>[...old,ws]);selectWorkspace(ws.id);setWsName("");setWsSlug("");},"Workspace created");}
  async function createExperiment(e:FormEvent){e.preventDefault();if(!workspaceId)return;await action(async()=>{
    await request(`${base}/experiments`,{method:"POST",body:JSON.stringify({name:expName,objective:expObjective,change_summary:"Local CPU recipe",validation_scope:"Pinned bundle and local preflight",code_ref:`local:${recipe}`,config:{recipe,notebook_type:notebookType,task_subtype:taskSubtype,run_config:{steps,preflight,task_subtype:taskSubtype}}})});setExpName("");setExpObjective("");
  },"Experiment saved");}
  async function launch(exp:Experiment){if(!launchProvider){setError("No launch provider is authorized for this workspace right now.");return;}if(launchProvider==="kaggle"&&!chosenLaunch){setError("Choose a Kaggle account the server reports as launch-ready for this workspace.");return;}const key=launchKeys.current.get(exp.id)||crypto.randomUUID();launchKeys.current.set(exp.id,key);await action(async()=>{const expRecipe=String(exp.config?.recipe||"training.linear_synthetic"),runConfig=(exp.config?.run_config||{}) as Record<string,unknown>;const result=await request<Run>(`${base}/experiments/${exp.id}/runs`,{method:"POST",headers:{"Idempotency-Key":key},body:JSON.stringify({provider:launchProvider,account_ref:launchProvider==="kaggle"?launchAccountRef:null,accelerator:launchProvider==="kaggle"?"CPU":null,steps:Number(runConfig.steps??40),seed:Number(runConfig.seed??17),preflight:runConfig.preflight!==false,task_subtype:String(runConfig.task_subtype||exp.config?.task_subtype||(expRecipe.startsWith("etc.")?"Processing":"Training"))})});launchKeys.current.delete(exp.id);setSelectedRun(result.id);setSection("Experiments");},launchProvider==="local"?"Run queued with a pinned local bundle":"Kaggle run intent accepted by the configured gate");}
  async function saveConfig(e:FormEvent){e.preventDefault();await action(async()=>{const parsed:Config={baseline:JSON.parse(resourceText.baseline),data:JSON.parse(resourceText.data),evaluation:JSON.parse(resourceText.evaluation)};if(Object.values(parsed).some(v=>!v||typeof v!=="object"||Array.isArray(v)))throw new Error("Each resource must be a JSON object");const next=await request<Config>(`${base}/config`,{method:"PUT",body:JSON.stringify(parsed)});const merged={...EMPTY_CONFIG,...next};setConfig(merged);setDraftConfig(merged);setResourceText({baseline:objectText(merged.baseline),data:objectText(merged.data),evaluation:objectText(merged.evaluation)});resourceDirtyRef.current=false;setResourceDirty(false);},"Workspace resources saved");}
  // Whether this proposal may be approved, and the truthful reason when it may not. The server
  // re-checks every one of these and stays the final authority; this only decides the hint.
  function proposalGate(req:RequestRecord):{eligible:boolean;reason:string}{
    const actor=identity?.id||"";
    if(!actor)return {eligible:false,reason:"The signed-in actor is not known yet."};
    // A saved proposal may be approved by its own author, or by the workspace owner acting on
    // someone else's proposal. The author and the approving actor are separate identities and are
    // shown separately; approving never rewrites who proposed the work.
    if(req.created_by!==actor&&chosenWorkspace?.role!=="owner")return {eligible:false,reason:"Only the request author or the workspace owner may approve a saved proposal."};
    if(chosenWorkspace?.role!=="owner")return {eligible:false,reason:"Approving spends shared local compute, which stays with the workspace owner."};
    // The server requires the configured coordinator owner as well as the workspace owner, because
    // approval spends the machine's shared local compute. Members who own their own workspace are
    // not that owner, so the control stays off instead of posting a request the server must refuse.
    if(!machineOwner)return {eligible:false,reason:"Approving spends shared local compute, which only the configured coordinator owner may do."};
    if(!canRunLocal)return {eligible:false,reason:"Local execution is not enabled for this workspace."};
    if(req.status!=="SUCCEEDED")return {eligible:false,reason:req.status==="WAITING_USER"?(req.required_action||"This request is waiting on its owner."):"Only a completed proposal can be approved."};
    if(req.autonomy!=="propose_only")return {eligible:false,reason:"Only a propose-only request can be approved here."};
    if(req.task_kind!=="TRAINING"&&req.task_kind!=="Processing")return {eligible:false,reason:"Only a Training or Processing proposal can be launched yet."};
    if(req.task_kind==="TRAINING"&&(req.metrics_allowed!==true||!req.evaluation||!Object.keys(req.evaluation).length))return {eligible:false,reason:"This Training proposal has no pinned evaluation contract."};
    if(req.task_kind==="Processing"&&req.metrics_allowed!==false)return {eligible:false,reason:"This Processing proposal must declare no score contract."};
    if(!req.baseline_id)return {eligible:false,reason:"This proposal is not pinned to a baseline experiment."};
    if(!experiments.some(item=>item.id===req.baseline_id))return {eligible:false,reason:"The pinned baseline is not in this workspace."};
    return {eligible:true,reason:""};
  }

  // The recipe a proposal's approval would run, as this page can honestly know it: the pinned
  // baseline experiment's own saved recipe, and only when that is absent the built-in recipe for the
  // task kind. It is used to check whether an account's custom allowance admits this proposal at all.
  function pinnedRecipeFor(req:RequestRecord){
    const experiment=experiments.find(item=>item.id===req.baseline_id);
    const saved=experiment&&typeof experiment.config?.recipe==="string"?experiment.config.recipe:"";
    return saved||(req.task_kind==="TRAINING"?"training.linear_synthetic":"etc.processing_csv");
  }
  const proposalScope=(requestId:string)=>approvalId(workspaceId,requestId,actor);
  // The exact key the readiness effect stores under. It names the workspace and the actor as well as
  // the account, so a value read in one scope is unreachable from another.
  const kaggleReadKey=(accountRef:string)=>`${workspaceId}\u0000${actor}\u0000${accountRef}`;
  // Every account the server reports as an actual custom-Kaggle candidate for this proposal. An
  // account whose allowance is not ready, or whose allowance does not admit the pinned recipe, is
  // listed with its real reason and is never offered as a launch target.
  function kaggleOptionsFor(req:RequestRecord){
    const recipe=pinnedRecipeFor(req);
    return authorizedKaggleAccounts.map(account=>{
      const entry=kaggleReadiness[kaggleReadKey(account.ref)];
      const status=entry?.status||null;
      const allowed=status?.allowed_recipes||[];
      const ready=Boolean(status&&status.ready===true&&(!allowed.length||allowed.includes(recipe)));
      const reason=!entry?"This account's custom Kaggle allowance has not been read yet."
        :!status?`This account's custom Kaggle allowance could not be read${entry.error?`: ${entry.error}`:""}.`
        :status.ready!==true?(status.reason||"This account's custom Kaggle allowance is not ready for a launch.")
        :allowed.length&&!allowed.includes(recipe)?`This allowance admits ${allowed.join(", ")}, not the pinned recipe ${recipe}.`
        :"";
      return {ref:account.ref,label:account.label,ready,reason,accelerators:acceleratorsOf(status),
        declared:typeof status?.accelerator==="string"?status.accelerator:""};
    });
  }
  // The exact target an approval click would spend, and the truthful reason when it cannot be spent.
  // A stored approval is frozen: its own recorded target is what a retry replays, whatever the
  // selectors say now, so an unknown result is never retried as a different launch.
  function proposalTargetFor(req:RequestRecord):{target:ApprovalTarget|null;reason:string}{
    const scopeId=proposalScope(req.id);
    const stored=approvals[scopeId];
    if(stored?.target)return {target:stored.target,reason:""};
    const choice=targetChoices[scopeId];
    const provider=choice?.provider||(canRunLocal?"local":canLaunchKaggle?"kaggle":"");
    if(provider==="local")return canRunLocal?{target:{provider:"local"},reason:""}
      :{target:null,reason:"Local execution is not enabled for this workspace."};
    if(provider!=="kaggle")return {target:null,reason:"This workspace authorizes no launch provider for your role."};
    if(!canLaunchKaggle)return {target:null,reason:"This workspace does not authorize a Kaggle launch for your role."};
    const option=kaggleOptionsFor(req).find(item=>item.ref===choice?.accountRef);
    if(!option)return {target:null,reason:"Choose the exact Kaggle account this proposal may spend; no account is selected for it yet."};
    if(!option.ready)return {target:null,reason:option.reason||"This account's custom Kaggle allowance is not ready for a launch."};
    const accelerator=choice?.accelerator&&option.accelerators.includes(choice.accelerator)?choice.accelerator:option.declared;
    return {target:{provider:"kaggle",account_ref:option.ref,...(accelerator?{accelerator}:{})},reason:""};
  }

  async function submitAsk(e:FormEvent){
    e.preventDefault();
    const workspace=workspaceRef.current,actor=actorRef.current,gen=scopeGenRef.current,draft=ask;
    if(!canWriteRequest){setError("Your workspace role is read-only, so a request cannot be saved here.");return;}
    if(!askMinutesValid){setError(`Choose a whole number of minutes from 1 to ${runtimeCap ?? 120}.`);return;}
    // An explicitly chosen profile is never rewritten into a different one. If the chosen agent
    // stops being available, the submission is refused with a reason instead of silently saving a
    // neutral request the author did not ask for.
    if(askRuntimeChoice==="member"&&!memberCliEnabled){setError("The member-local profile is not enabled on this coordinator right now, so this request cannot use your own machine. Choose another agent or save the request only.");return;}
    if(askRuntimeChoice==="shared"&&!runtimeUsable){setError("The coordinator agent is not usable right now, so it cannot be selected. Choose another agent or save the request only.");return;}
    // A neutral save sends empty selection fields, which the schema accepts and the server persists
    // as a durable WAITING_USER request. The coordinator agent is only ever selected when the
    // descriptor resolved it and this actor is the machine owner.
    const submittedProfile=memberAgent?"member-local":sharedAgent?(runtime?.profile||""):"";
    const body={text:draft,task_kind:askType,agent_profile:submittedProfile,runtime_kind:(sharedAgent||memberAgent)?"cli":"",budget:{max_minutes:askMinutes,max_repair_attempts:0},autonomy:"propose_only"};
    // The key covers the whole submitted body -- text, task kind, the exact budget numbers, the
    // profile, the runtime kind and the autonomy -- so retrying an unchanged body replays one intent
    // while any change to it (including the constant repair budget) mints a new one.
    const scope=[workspace,actor,body.text,body.task_kind,String(body.budget.max_minutes),String(body.budget.max_repair_attempts),body.agent_profile,body.runtime_kind,body.autonomy].join("\u0000");
    const target=askKeyTarget(scope);
    // The single-flight guard is taken before anything else is touched: a blocked second caller must
    // not mint an unknown intent that no request will ever carry. Unknown keys are never evicted, so
    // an allocation nobody uses would be a permanent hole in the page's bounded map.
    if(askIntentRef.current)return;
    const known=askKeys.current.get(scope);
    let key=known||"";
    if(!known){
      // When this target or the page is full, a *new* distinct intent is refused here with a retry
      // hint while every known intent keeps working.
      const owned=[...askKeys.current.keys()].filter(item=>askKeyTarget(item)===target).length;
      if(owned>=ASK_KEYS_PER_TARGET||askKeys.current.size>=ASK_KEYS_PAGE){
        setAskKeyRefusal("This browser is holding too many unsaved request intents for this workspace. Review the saved requests above and retry one of them, or keep this exact intent and send it again once the earlier ones are acknowledged.");
        return;
      }
      askIntentRef.current=true;
      key=crypto.randomUUID();
      askKeys.current.set(scope,key);
    } else {
      askIntentRef.current=true;
    }
    const busyToken=++busyOwnerRef.current;
    // What the user saw when they pressed the button -- the runtime decision *and* the selected
    // runtime, task kind and budget -- captured before the await. A change to either one, including
    // changing the selection away and back, makes this response unable to clear the draft or write
    // a notice; the row it still persisted is published from the server's own response.
    const epoch=runtimeEpochRef.current;
    setBusy(true);setError("");setNotice("");
    try{
      const created=await request<RequestRecord>(`${workspacePath(workspace)}/requests`,{method:"POST",headers:{"Idempotency-Key":key},body:JSON.stringify(body)});
      // Only the intent this call minted may be cleared, and only while that exact dispatch is still
      // the one on screen. A response that can no longer render keeps its key: that key is what makes
      // the next retry the same intent instead of a second save.
      if(scopeCurrent(workspace,actor,gen)&&askKeys.current.get(scope)===key)askKeys.current.delete(scope);
      if(scopeCurrent(workspace,actor,gen))setAskKeyRefusal("");
      if(!scopeCurrent(workspace,actor,gen))return;
      setRequests(old=>[created,...old.filter(item=>item.id!==created.id)]);
      // A response that landed after the runtime decision changed may still add its own row (the
      // server persisted it), but it never relabels the notice or clears a draft the user kept.
      if(epoch===runtimeEpochRef.current){
        setAsk(current=>current===draft?"":current);
        setNotice(submittedProfile?`Request saved for the coordinator agent profile ${submittedProfile}; its status reflects the server's own response.`:"Request saved with no agent selected, so it waits for the coordinator owner's runtime decision.");
      }
    }catch(err){
      if(scopeCurrent(workspace,actor,gen))setError((err as Error).message);
    }finally{
      // Release only what this call took. A scope the user has left never clears the busy state of
      // whatever is running in the scope that is current now.
      askIntentRef.current=false;
      if(busyOwnerRef.current===busyToken)setBusy(false);
    }
  }

  async function approveProposal(req:RequestRecord){
    const gate=proposalGate(req);
    if(!gate.eligible){setError(gate.reason);return;}
    const workspace=workspaceRef.current,actor=actorRef.current,gen=scopeGenRef.current;
    const id=approvalId(workspace,req.id,actor);
    // A synchronous ref, set before any await: a double click or a same-frame concurrent call is
    // refused here, before React re-renders, so two launch intents can never be opened.
    if(approvalIntentRef.current.has(id))return;
    // The approval spends one exact target: the one already frozen for this proposal when there is
    // one, otherwise the provider, account and accelerator chosen beside this row. It is part of the
    // intent fingerprint below, so switching the target cannot reuse an approval stored for another.
    const resolution=proposalTargetFor(req);
    if(!resolution.target){setError(resolution.reason);return;}
    approvalIntentRef.current.add(id);
    setApproving(old=>({...old,[id]:true}));
    const proposalIdentity=proposalIdentityOf(req);
    const {key,existing,conflict,bodyHash,frozen,reason:conflictReason}=approvalIntentFor(workspace,req.id,actor,proposalIdentity,resolution.target);
    if(conflict||!frozen){
      // A stored approval key for this scope describes a different proposal or body. Launching
      // would open a second intent under a second key, so this stops and asks for a resolution.
      approvalIntentRef.current.delete(id);
      setApproving(old=>{const next={...old};delete next[id];return next;});
      setError(conflictReason);
      return;
    }
    const target=frozen;
    // The exact body and the exact target are persisted together with the key BEFORE the POST, so a
    // reload or an ambiguous transport result retries the same launch intent instead of opening a
    // second one, and the target is never re-derived from a selector that has since moved.
    const draft:ApprovalRecord={workspaceId:workspace,requestId:req.id,actorId:actor,proposalIdentity,bodyHash,key,target,runId:existing?.runId,acceptedAt:existing?.acceptedAt};
    if(!existing){
      const persisted=writeApprovalRecord(draft);
      setApprovalStoreWritable(persisted);
      if(!persisted){
        // Without a durable key this browser cannot tell a retry from a new intent, so nothing is
        // launched and no new key is minted for an intent that may already exist upstream.
        approvalIntentRef.current.delete(id);
        setApproving(old=>{const next={...old};delete next[id];return next;});
        setError("This browser cannot store the approval key, so the launch was not sent. Allow site storage for this page, reload, and retry the same proposal.");
        return;
      }
    } else if(!existing.target){
      // A legacy record whose key is reused for its provable local intent: the same key is written
      // back with the now-known target, so no second launch intent can appear. A failed write leaves
      // the legacy record exactly as it was; the retry below still posts its frozen target.
      writeApprovalRecord(draft);
    }
    setApprovals(old=>({...old,[id]:draft}));
    setSettlements(old=>{const next={...old};delete next[id];return next;});
    setError("");setNotice("");
    const providerLabel=target.provider==="kaggle"?"Kaggle":"local";
    try{
      const run=await approveProposalRun(workspace,req.id,key,target);
      // The key and the accepted run id are kept after 202: this row now offers "View run"
      // instead of posting a second launch intent.
      const accepted:ApprovalRecord={...draft,runId:run.id,acceptedAt:new Date().toISOString()};
      const restorable=writeApprovalRecord(accepted);
      setApprovals(old=>({...old,[id]:accepted}));
      setSettlements(old=>({...old,[id]:{kind:"ok",text:restorable?`One ${providerLabel} run accepted · ${run.id.slice(0,12)} · ${run.status}`:`One ${providerLabel} run accepted · ${run.id.slice(0,12)} · this page could not re-store the acceptance record, so it may not survive a reload`}}));
      setApprovalStoreWritable(restorable);
      if(!scopeCurrent(workspace,actor,gen))return;
      setNotice(`Proposal approved; one ${providerLabel} run was queued from the pinned baseline.`);
      await refresh(workspace,gen);
      if(!scopeCurrent(workspace,actor,gen))return;
      setSelectedRun(run.id);setSection("Experiments");
    }catch(err){
      const message=(err as Error).message;
      setSettlements(old=>({...old,[id]:{kind:"error",text:message}}));
      if(scopeCurrent(workspace,actor,gen))setError(message);
    }finally{approvalIntentRef.current.delete(id);setApproving(old=>{const next={...old};delete next[id];return next;});}
  }
  async function cancel(run:Run){await action(()=>request(`${base}/runs/${run.id}/cancel`,{method:"POST"}),"Cancellation requested; waiting for process confirmation");}
  async function resumeRun(run:Run){const key=launchKeys.current.get("resume:"+run.id)||crypto.randomUUID();launchKeys.current.set("resume:"+run.id,key);await action(async()=>{const next=await request<Run>(`${base}/runs/${run.id}/resume`,{method:"POST",headers:{"Idempotency-Key":key},body:JSON.stringify({additional_steps:steps})});launchKeys.current.delete("resume:"+run.id);setSelectedRun(next.id);},"Checkpoint resume queued as a linked run");}
  async function addNote(e:FormEvent){e.preventDefault();if(!selectedRun)return;await action(async()=>{await request(`${base}/runs/${selectedRun}/notes`,{method:"POST",body:JSON.stringify({body:note})});setNote("");},"Note added");}
  async function addComment(e:FormEvent){
    e.preventDefault();if(!selectedRun)return;const runId=selectedRun,scope=workspaceId,draft=commentDraft;
    await action(async()=>{await request(`${workspacePath(scope)}/runs/${runId}/comments`,{method:"POST",body:JSON.stringify({body:draft})});if(selectionRef.current.workspaceId!==scope||selectionRef.current.selectedRun!==runId)return;setCommentDraft("");const next=await request<typeof comments>(`${workspacePath(scope)}/runs/${runId}/comments`);if(selectionRef.current.workspaceId===scope&&selectionRef.current.selectedRun===runId)setComments(next);},"Comment added");
  }
  async function previewArtifact(a:Artifact){
    const runId=selectedRun,scope=workspaceId,comparisonId=comparePeer?.id||"",token=++previewRequestRef.current,requestScope=()=>token===previewRequestRef.current&&selectionRef.current.workspaceId===scope&&selectionRef.current.selectedRun===runId&&selectionRef.current.comparisonId===comparisonId;
    setError("");setPreviewPendingId(a.id);setArtifactPreview({name:a.relative_path,text:"Loading artifact preview…"});
    try{const text=await readBoundedText(`${workspacePath(scope)}/runs/${runId}/artifacts/${encodeURIComponent(a.id)}/content`);if(requestScope())setArtifactPreview({name:a.relative_path,text});}
    catch(e){if(requestScope()){const message=(e as Error).message;setError(message);setArtifactPreview({name:a.relative_path,text:`Preview unavailable: ${message}`});}}
    finally{if(requestScope())setPreviewPendingId(null);}
  }
  async function showSourceDiff(){
    if(!selected||!comparePeer)return;
    const currentRun=selected.id,candidate=comparePeer.id,scope=workspaceId,token=++diffRequestRef.current,deadline=Date.now()+15_000;
    const stillCurrent=()=>token===diffRequestRef.current&&selectionRef.current.workspaceId===scope&&selectionRef.current.selectedRun===currentRun&&selectionRef.current.comparisonId===candidate;
    setError("");setDiffPending(true);setCompareOpen(true);setSourceDiff("Loading pinned source and configuration diff…");
    try{
      const [verdict,older,newer]=await Promise.all([request<Record<string,unknown>>(`${workspacePath(scope)}/runs/${candidate}/compare/${currentRun}`,undefined,10_000),request<Artifact[]>(`${workspacePath(scope)}/runs/${candidate}/artifacts`,undefined,10_000),request<Artifact[]>(`${workspacePath(scope)}/runs/${currentRun}/artifacts`,undefined,10_000)]);
      if(!stillCurrent())return;setComparisonVerdict(verdict);
      const relevant=(items:Artifact[])=>items.filter(item=>item.kind==="config"||item.relative_path==="workload.py"||item.relative_path.startsWith("source/"));
      const leftByPath=new Map(relevant(older).map(item=>[item.relative_path,item])),rightByPath=new Map(relevant(newer).map(item=>[item.relative_path,item]));
      const paths=[...new Set([...leftByPath.keys(),...rightByPath.keys()])].sort().slice(0,16),sections:string[]=[];let total=0;
      for(const path of paths){
        if(!stillCurrent())return;if(Date.now()>=deadline)throw new Error("Source/config diff timed out after 15 seconds.");const a=leftByPath.get(path),b=rightByPath.get(path);
        const fetchText=async(runId:string,item?:Artifact)=>item?readBoundedText(`${workspacePath(scope)}/runs/${runId}/artifacts/${encodeURIComponent(item.id)}/content`,250_000,Math.min(10_000,Math.max(1,deadline-Date.now()))):"";
        const [before,after]=await Promise.all([fetchText(candidate,a),fetchText(currentRun,b)]);if(!stillCurrent())return;
        total+=before.length+after.length;if(total>1_000_000){sections.push("[Diff truncated at the aggregate local size limit.]");break;}
        if(before!==after)sections.push(unifiedChange(before,after).replace("--- previous pinned source",`--- comparison candidate ${path}`).replace("+++ selected pinned source",`+++ selected run ${path}`));
      }
      if(paths.length===16&&(leftByPath.size>16||rightByPath.size>16))sections.push("[Only the first 16 pinned source/config files are shown.]");
      if(stillCurrent()){setSourceDiff(sections.join("\n\n")||"Pinned source, helper modules and configuration are identical.");setCompareOpen(true);}
    }catch(e){if(stillCurrent()){const message=(e as Error).message;setError(message);setSourceDiff(`Diff unavailable: ${message}`);setCompareOpen(true);}}
    finally{if(stillCurrent())setDiffPending(false);}
  }

  return <div className={`app theme-${theme}`}>
    <aside className="rail" aria-label="Primary navigation">
      <div className="brand"><span className="brand-mark" aria-hidden="true">◈</span><span>AILAB<small>LOCAL WORKBENCH</small></span></div>
      <div className="workspace-picker"><label htmlFor="workspace">WORKSPACE</label><select id="workspace" value={workspaceId} onChange={e=>selectWorkspace(e.target.value)}><option value="">Select workspace</option>{workspaces.map(ws=><option key={ws.id} value={ws.id}>{ws.name}</option>)}</select></div>
      <nav className="nav-group">{(["Experiments","Resources","Settings"] as Section[]).map((item,index)=><button key={item} className={`nav-item ${section===item?"active":""}`} aria-current={section===item?"page":undefined} onClick={()=>setSection(item)}><span className="nav-icon" aria-hidden="true">{["◫","▤","⚙"][index]}</span>{item}</button>)}</nav>
      <div className="rail-spacer"/><div className="coordinator"><i className={`live-dot ${connected?"":"offline"}`}/><div><strong>Local coordinator</strong><small>{globalRefreshing?"Checking connection…":(connected?(identity?.mode==="local"?"Connected · SQLite":"Connected"):"Offline · retrying")}</small></div></div>
      <div className="rail-footer"><button className="icon-button" onClick={()=>setTheme(theme==="dark"?"light":"dark")} aria-label={`Switch to ${theme==="dark"?"light":"dark"} theme`}>{theme==="dark"?"☼":"◐"}</button><span>{identity?.id||"Local user"}</span><a href={`${API}/docs`} target="_blank" rel="noreferrer">API ↗</a></div>
    </aside>
    <main className="main">
      <header className="topbar"><div><div className="eyebrow">{label} <span aria-hidden="true">/</span> {section.toUpperCase()}</div><h1>{section}</h1></div><div className="top-actions"><span className="refresh-time">{globalRefreshing?"Checking connection…":(connected?`Synced ${lastUpdated?new Date(lastUpdated).toLocaleTimeString([], {hour:"2-digit",minute:"2-digit",second:"2-digit"}):""}`:"API unavailable")}</span><button className="button subtle" onClick={()=>void refreshAll()} disabled={busy||globalRefreshing} aria-busy={globalRefreshing}>{globalRefreshing?"Refreshing…":"↻ Refresh"}</button></div></header>
      {error&&<div className="alert error" role="alert"><strong>Could not complete request</strong><span>{error}</span><button onClick={()=>setError("")} aria-label="Dismiss">×</button></div>}{notice&&<div className="alert success" role="status">{notice}<button onClick={()=>setNotice("")} aria-label="Dismiss">×</button></div>}
      {!workspaceId ? <section className="welcome"><div className="eyebrow">GET STARTED</div><h2>Create a local workspace</h2><p>Workspace history, run intent and evidence are stored in a separate SQLite file on this coordinator.</p>{globalCaps.can_create_workspace?<form onSubmit={createWorkspace} className="inline-form"><input aria-label="Workspace name" required placeholder="Competition or project name" value={wsName} onChange={e=>setWsName(e.target.value)}/><input aria-label="Workspace slug" required pattern="[a-z0-9]+(-[a-z0-9]+)*" placeholder="project-name" value={wsSlug} onChange={e=>setWsSlug(e.target.value)}/><button className="button primary" disabled={busy}>{busy?"Creating workspace…":"Create workspace"}</button></form>:<p className="muted" role="status">You have no workspace yet, and only the configured coordinator owner can create one in this mode. Ask the coordinator to add you to a workspace; everything you are granted appears here.</p>}</section> : <>
      {section==="Experiments"&&<>
        <nav className="resource-tabs" aria-label="Experiment workspace tabs">{(["overview","baseline","data","evaluation"] as const).map(tab=><button key={tab} aria-current={resourceTab===tab?"page":undefined} className={resourceTab===tab?"active":""} onClick={()=>setResourceTab(tab)}>{tab==="overview"?"Overview":tab[0].toUpperCase()+tab.slice(1)}</button>)}</nav>
        {resourceTab==="overview"?<>
        <section className="summary-grid"><Metric label="Experiments" value={experiments.length}/><Metric label="Active runs" value={active.length}/><Metric label="Completed" value={history.filter(r=>r.status==="SUCCEEDED").length}/><Metric label="Agent requests" value={requests.length}/></section>
        <div className="content-grid"><section className="panel experiment-panel"><div className="panel-head"><div><div className="eyebrow">WORKSPACE</div><h2>Experiment queue</h2></div><span className="count">{experiments.length} total</span></div>
          <details className="create-form"><summary>New experiment <span>Use a built-in, pinned local CPU recipe</span></summary><form onSubmit={createExperiment}><div className="form-grid"><label>Name<input required value={expName} onChange={e=>setExpName(e.target.value)} placeholder="Baseline sweep"/></label><label>Notebook type<select value={notebookType} onChange={e=>{const type=e.target.value as "TRAINING"|"ETC";setNotebookType(type);setTaskSubtype(type==="TRAINING"?"Training":"Processing");setRecipe(type==="TRAINING"?"training.linear_synthetic":"etc.processing_csv");}}><option value="TRAINING">Training</option><option value="ETC">ETC task</option></select></label><label>ETC subtype<select value={taskSubtype} disabled={notebookType!=="ETC"} onChange={e=>setTaskSubtype(e.target.value)}>{["EDA","Processing","Testing","Other"].map(item=><option key={item}>{item}</option>)}</select></label><label className="wide">Recipe<select value={recipe} onChange={e=>setRecipe(e.target.value)}>{notebookType==="TRAINING"?<option value="training.linear_synthetic">CPU training · synthetic sample</option>:<option value="etc.processing_csv">CSV processing · local sample</option>}</select></label><label className="wide">Objective<input required value={expObjective} onChange={e=>setExpObjective(e.target.value)} placeholder="What should this run measure?"/></label><label>Steps<input type="number" min={1} max={10000} value={steps} onChange={e=>setSteps(Number(e.target.value))}/></label><label className="check-label"><input type="checkbox" checked={preflight} onChange={e=>setPreflight(e.target.checked)}/> Run bounded preflight before main job</label></div><button className="button primary" disabled={busy||!expName||!expObjective||!canWriteWorkload}>Save experiment</button></form></details>
          <div className="list-head"><span>NAME / OBJECTIVE</span><span>RECIPE</span><span>UPDATED</span><span/></div>
          {experiments.map(exp=><div className="experiment-row" key={exp.id}><div><strong>{exp.name}</strong><small>{exp.change_summary||exp.objective}</small></div><code>{String(exp.config?.recipe||"—")}</code><span className="muted">{exp.status}</span><button className="button mini primary" disabled={busy||!launchProvider||(launchProvider==="kaggle"?(!chosenLaunch||!canLaunchKaggle):!canRunLocal)} onClick={()=>void launch(exp)}>Start run</button></div>)}
          {!experiments.length&&<div className="empty-state"><span>◫</span><strong>No experiments yet</strong><small>Create an experiment above, then start a run from its pinned local recipe.</small></div>}
          <details className="requests-box" open><summary>Request work <span className="count">{requests.length} saved</span></summary>
          <form className="ask-form" onSubmit={submitAsk}><label className="sr-only" htmlFor="ask">Describe a task</label><textarea id="ask" value={ask} onChange={e=>setAsk(e.target.value)} placeholder="Describe a research or analysis task…" required/><div><select aria-label="Task type" value={askType} onChange={e=>{selectionChanged();setAskType(e.target.value);}}>{["TRAINING","EDA","Processing","Testing","Other"].map(x=><option key={x} value={x}>{x+(["EDA","Testing","Other"].includes(x)?" · proposal only":"")}</option>)}</select><label>Agent<select aria-label="Agent profile" value={askRuntimeChoice} onChange={e=>{selectionChanged();setAskRuntimeChoice(e.target.value==="member"?"member":e.target.value==="shared"?"shared":"save");}}><option value="save">Save request only</option>{(runtimeConfigured||askRuntimeChoice==="shared")&&<option value="shared" disabled={!runtimeUsable}>Use coordinator agent · {runtime?.profile||"no profile resolved"} · cap {runtimeCap??"—"} min / {runtime?.max_repairs??"—"} repairs{!(runtimeConfigured&&runtimeUsable)?" · unavailable right now":""}</option>}{(memberCliEnabled||askRuntimeChoice==="member")&&<option value="member" disabled={!memberCliEnabled}>Use my own machine · member-local{memberCliEnabled?" · runs on your connector":" · unavailable on this coordinator"}</option>}</select></label><label>Budget (minutes)<input aria-label="Agent time budget in minutes" type="number" min={1} max={runtimeCap??120} value={askMinutes} onChange={e=>{askMinutesTouched.current=true;selectionChanged();setAskMinutes(Number(e.target.value));}}/></label><span className="muted">{askHint}</span>{["EDA","Testing","Other"].includes(askType)&&<small className="muted">Proposal only · this kind cannot be approved or run from this screen. To execute it, create a New experiment with Notebook type ETC and subtype {askType}.</small>}{askCapExceeded&&<small className="warning-text" role="alert">Cap is {runtimeCap} minutes for this coordinator; lower the budget or ask the owner to raise it.</small>}<button className="button subtle" disabled={busy||!ask||Boolean(askBlockedReason)} title={askBlockedReason||undefined} aria-describedby={askBlockedReason?"ask-blocked":undefined}>Submit request ↗</button></div>{askBlockedReason&&<small className="warning-text" id="ask-blocked" role="status">{askBlockedReason}</small>}{askKeyRefusal&&<div className="alert warning">{askKeyRefusal}</div>}</form>
          {requests.map(req=>{
            const gate=proposalGate(req);
            const scopeId=approvalId(workspaceId,req.id,identity?.id||"");
            const approval=approvals[scopeId];
            const settlement=settlements[scopeId];
            const pending=Boolean(approving[scopeId]);
            // Reconcile an already-accepted intent. The run carrying this approval's own request_key
            // is authoritative; when that key is gone, the server's frozen execution spec still names
            // the request, actor, baseline and diff this run was launched from, so a reload can offer
            // "View run" without ever launching again.
            const keyedRun=approval?.key?runs.find(item=>item.request_key===approval.key&&(!actor||!item.requested_by||item.requested_by===actor)):undefined;
            const acceptedRun=keyedRun||authoritativeRunFor(req,runs,actor,workspaceId);
            // A launch is accepted only when this workspace's own run list proves it. A cached
            // runId whose run is not visible here stays unconfirmed instead of being trusted out of
            // scope, and a persisted key with no run yet offers a retry under that same key rather
            // than minting a second approval for what may be the same intent.
            const accepted=acceptedRun?acceptedRun.id:"";
            const awaiting=Boolean(approval?.key)&&!acceptedRun;
            const gateNow=accepted?{eligible:true,reason:""}:gate;
            const pinnedDiff=req.diff_sha256||req.report?.diff_sha256||"";
            const evidence=req.report?.evidence;
            const mode=req.task_kind==="TRAINING"?"Local CPU · synthetic training":"Local CPU · output only";
            // The target controls beside THIS proposal. Once an approval is stored the target is
            // frozen, so the row shows the stored target instead of controls that could imply it
            // can still be moved: a retry always replays the exact stored body and key.
            const frozenTarget=approval?.target;
            const choice=targetChoices[scopeId];
            const provider=choice?.provider||(canRunLocal?"local":canLaunchKaggle?"kaggle":"");
            const options=kaggleOptionsFor(req);
            const chosenOption=options.find(item=>item.ref===choice?.accountRef)||null;
            const resolution=proposalTargetFor(req);
            const accelerators=chosenOption?.accelerators||[];
            const accelerator=choice?.accelerator&&accelerators.includes(choice.accelerator)?choice.accelerator:(chosenOption?.declared||"");
            const setChoice=(next:{provider?:"local"|"kaggle";accountRef?:string;accelerator?:string})=>
              setTargetChoices(old=>({...old,[scopeId]:{provider:next.provider||provider,accountRef:next.accountRef!==undefined?next.accountRef:(choice?.accountRef||""),accelerator:next.accelerator!==undefined?next.accelerator:(choice?.accelerator||"")}}));
            return <div className="request-row" key={req.id}><div>
              <strong>{req.text}</strong>
              <small>{req.task_kind} · {req.stages.map(s=>`${s.stage}: ${s.state}`).join(" / ")}</small>
              <small className="warning-text">{req.waiting_reason} {req.required_action}{req.missing_items?.length?` Missing: ${req.missing_items.join(", ")}.`:""}</small>
              <small>{mode} · proposed by {req.created_by||"unknown"} · {req.agent_profile?`agent profile ${req.agent_profile}`:"no agent selected"} · proposal {req.id.slice(0,12)}</small>
              {req.baseline_id&&<small>Pinned baseline {req.baseline_id.slice(0,12)}{pinnedDiff?` · proposal diff SHA ${pinnedDiff.slice(0,12)}`:""}{req.files?.length?` · validated files ${req.files.join(", ")}`:""}</small>}
              {evidence&&<small>Static validation only: {String(evidence.source_validation||"unreported")}, executed {String(evidence.source_executed)}, runtime verified {String(evidence.runtime_verified)}, comparability {String(req.report?.comparability||"UNVERIFIED")}</small>}
              {["EDA","Testing","Other"].includes(req.task_kind)&&<small className="muted">Proposal only · this kind is a saved plan and this screen makes no claim that it can be approved or executed.</small>}
              {req.status==="SUCCEEDED"&&<small className="muted">{accepted?"Proposal prepared, then approved once.":awaiting?"Proposal prepared; an approval is stored here but its execution is unconfirmed.":"Proposal prepared only; nothing has run from it yet."}</small>}
              {(accepted||awaiting)&&<RequestExecutionFacts workspaceId={workspaceId} requestId={req.id} actor={actor} runId={accepted}/>}
              {frozenTarget
                ? <small className="muted">Stored approval target · {frozenTarget.provider==="kaggle"?`Kaggle · ${frozenTarget.account_ref||"account not recorded"}${frozenTarget.accelerator?` · ${frozenTarget.accelerator}`:""}`:"Local CPU"} · frozen when this approval was first sent, so a retry replays it unchanged.</small>
                : <div className="run-target proposal-target">
                    <label>Launch target<select aria-label={`Launch target for ${req.id.slice(0,12)}`} value={provider} disabled={!allowedProviders.length||pending} onChange={e=>setChoice({provider:e.target.value as "local"|"kaggle"})}><option value="" disabled>No provider authorized for this workspace</option><option value="local" disabled={!canRunLocal}>Local CPU{canRunLocal?"":" · not enabled here"}</option><option value="kaggle" disabled={!canLaunchKaggle||!options.length}>Kaggle · custom allowance</option></select></label>
                    <label>Kaggle account<select aria-label={`Kaggle account for ${req.id.slice(0,12)}`} value={choice?.accountRef||""} disabled={provider!=="kaggle"||pending} onChange={e=>setChoice({accountRef:e.target.value})}><option value="">Select exact account</option>{options.map(item=><option key={item.ref} value={item.ref}>{item.label}{item.ready?"":" · not ready"}</option>)}</select></label>
                    <label>Accelerator<select aria-label={`Accelerator for ${req.id.slice(0,12)}`} value={accelerator} disabled={provider!=="kaggle"||!accelerators.length||pending} onChange={e=>setChoice({accelerator:e.target.value})}>{accelerators.length?accelerators.map(item=><option key={item} value={item}>{item}</option>):<option value="">No device declared by this account's allowance</option>}</select></label>
                    <span className="muted">{provider==="kaggle"
                      ? options.length?(!chosenOption?"Choose the exact account this proposal may spend.":chosenOption.ready?`Ready on the account's own custom allowance${accelerator?` · device ${accelerator}`:""}; this workspace's grant and the account's allowance are the authority.`:chosenOption.reason)
                        :"This workspace has no identity-verified Kaggle account to approve onto."
                      :provider==="local"?"Runs the pinned local CPU recipe on this coordinator.":"This workspace authorizes no launch provider for your role."}</span>
                    {provider==="kaggle"&&<button className="text-link" disabled={pending} onClick={()=>setKaggleReadNonce(value=>value+1)}>Recheck allowances</button>}
                  </div>}
              <div className="proposal-action">
                {accepted
                  ? <button className="button mini subtle" onClick={()=>{setSelectedRun(accepted);setSection("Experiments");}}>View run {accepted.slice(0,12)}</button>
                  : <button className="button mini primary" disabled={!gateNow.eligible||pending||!resolution.target} aria-busy={pending} title={gateNow.eligible?(resolution.target?undefined:resolution.reason):gateNow.reason} onClick={()=>void approveProposal(req)}>{pending?"Approving…":awaiting?"Retry stored approval":"Approve & run"}</button>}
                {!gateNow.eligible&&!accepted&&<small className="muted">{gateNow.reason}</small>}
                {gateNow.eligible&&!accepted&&!resolution.target&&<small className="muted">{resolution.reason}</small>}
                {awaiting&&<small className="muted">An approval for this proposal is already stored in this browser, but no run for it is visible in this workspace yet, so its execution is unconfirmed. Retrying reuses that same approval key and target instead of starting a second intent.</small>}
                {!approvalStoreWritable&&<small className="warning-text">This browser could not store the approval key, so a launch from here is refused rather than risked as a duplicate.</small>}
              </div>
              {settlement&&<small className={settlement.kind==="ok"?"proposal-ok":"warning-text"}>{settlement.text}</small>}
            </div><span className="pill waiting">{req.status}</span></div>;})}
          </details>
        </section>
         <section className="panel runs-panel"><div className="panel-head"><div><div className="eyebrow">EXECUTION</div><h2>Runs</h2></div><span className="count">{runs.length}</span></div><div className="run-target"><label>Provider<select aria-label="Run provider" value={launchProvider} disabled={!allowedProviders.length} onChange={e=>setLaunchProvider(e.target.value as "local"|"kaggle"|"")}><option value="" disabled>No provider authorized for this workspace</option><option value="local" disabled={!canRunLocal}>Local CPU{canRunLocal?"":" · coordinator only"}</option><option value="kaggle" disabled={!canLaunchKaggle||!launchCandidates.length}>Kaggle · exact account</option></select></label><label>Kaggle account<select aria-label="Kaggle account" value={launchAccountRef} disabled={launchProvider!=="kaggle"} onChange={e=>setLaunchAccountRef(e.target.value)}><option value="">Select exact account</option>{launchCandidates.map(candidate=><option key={candidate.ref} value={candidate.ref}>{candidate.label}{candidate.granted?"":" · not granted here"}</option>)}</select></label>{!launchProvider&&<span className="muted">This workspace authorizes no launch provider for your role. Ask the workspace owner for write access or an account grant.</span>}{launchProvider==="kaggle"&&<span className="muted">{chosenLaunch?(chosenLaunch.granted?"Granted to this workspace and ready to launch.":"Ready on this coordinator; this workspace has no grant, which the configured owner policy permits."):"No account is both authorized for you here and operationally ready right now."}</span>}</div><div className="run-tabs"><span>Active <b>{active.length}</b></span><span>History <b>{history.length}</b></span><input aria-label="Search runs" value={runSearch} onChange={e=>setRunSearch(e.target.value)} placeholder="Search runs…"/></div>
          {filteredRuns.map(run=><button className={`run-row ${selectedRun===run.id?"selected":""}`} key={run.id} onClick={()=>setSelectedRun(run.id)}><span className={`run-indicator ${run.status.toLowerCase()}`}/><span className="run-main"><strong>{experiments.find(e=>e.id===run.experiment_id)?.name||run.experiment_id.slice(0,16)}</strong><small>{run.id.slice(0,16)} · {time(run.created_at)}</small></span><span className={`pill ${run.status.toLowerCase()}`}>{run.status.replaceAll("_"," ")}</span><span className="run-metric">{run.primary_metric_name?`${run.primary_metric_name} ${run.primary_metric_value?.toPrecision(4)}`:"—"}</span></button>)}
          {!runs.length&&<div className="empty-state compact-empty"><strong>No runs recorded</strong><small>Starting an experiment creates a durable local run intent.</small></div>}
        </section></div>
        {selected&&<section className="panel inspector"><div className="panel-head"><div><div className="eyebrow">RUN INSPECTOR · {selected.id}</div><h2>{experiments.find(e=>e.id===selected.experiment_id)?.name||selected.experiment_id}</h2></div><div className="inspector-actions"><span className={`pill ${selected.status.toLowerCase()}`}>{selected.status}</span>{ACTIVE.has(selected.status)&&selected.status!=="SUBMISSION_UNCERTAIN"&&<button className="button danger" disabled={busy||!canCancelOwn} title={canCancelOwn?undefined:"Your workspace role is read-only."} onClick={()=>void cancel(selected)}>Cancel run</button>}{["FAILED","CANCELLED"].includes(selected.status)&&artifacts.some(item=>item.kind==="checkpoint")&&<button className="button primary" disabled={busy} onClick={()=>void resumeRun(selected)}>Resume from checkpoint</button>}<button className="icon-button" aria-label="Close run inspector" onClick={()=>setSelectedRun("")}>×</button></div></div>
          {selected.status==="SUBMISSION_UNCERTAIN"&&<div className="alert warning">{selected.error_message||"This exact attempt needs reconciliation. It will not be launched again automatically."}</div>}{selected.status==="FAILED"&&selected.error_message&&<div className="alert error"><strong>Run failed</strong><span>{selected.error_message}</span></div>}
          <div className="run-progress"><div><span>{selected.provider} · {selected.account_ref||"local account"} · {selected.accelerator||"CPU"}</span><strong>{Math.round((selected.progress||0)*100)}%</strong></div><div className="progress-track"><i style={{width:`${Math.round((selected.progress||0)*100)}%`}}/></div><small>Requested by {selected.requested_by} · Started {time(selected.started_at)} · ETA {selected.eta_seconds==null?"—":`${Math.ceil(selected.eta_seconds/60)} min`}</small></div>
          <div className="inspector-grid"><div><h3>Measured results</h3><p className="muted">{latestMeasurement?`Latest sample ${measurementAge!<10?"fresh":"stale"} · ${measurementAge}s ago`:(selected.status==="RUNNING"?"No telemetry sample received yet":"No telemetry sample recorded")}</p><div className="metric-list">{Object.keys(selected.metrics||{}).length?Object.entries(selected.metrics).map(([k,v])=><Metric key={k} label={k} value={Number(v).toPrecision(6)}/>):<span className="muted">{selectedIsEtc?"No metric registered for this task":"No measured values yet"}</span>}</div>{selected.primary_metric_name&&<div className="metric-history"><h3>Observed {selected.primary_metric_name} history <small>{metricHistory.length} saved snapshots</small></h3>{metricHistory.length?<svg viewBox="0 0 240 56" role="img" aria-label={`${selected.primary_metric_name} measured values over time`}><polyline fill="none" stroke="var(--mint)" strokeWidth="2" points={metricHistory.map((value,index)=>`${metricHistory.length===1?120:index*240/(metricHistory.length-1)},${48-(value-Math.min(...metricHistory))/(Math.max(...metricHistory)-Math.min(...metricHistory)||1)*40}`).join(" ")}/>{metricHistory.length===1&&<circle cx="120" cy="28" r="4" fill="var(--mint)"/>}</svg>:<span className="muted">No historical metric snapshots have been recorded.</span>}</div>}<WandbTrackingPanel key={"tracking:"+workspaceId+":"+selected.id+":"+actor} workspaceId={workspaceId} runId={selected.id} workspaceRole={chosenWorkspace?.role} canAdminIntegrations={canAdminIntegrations} preferredMetric={selected.primary_metric_name} isEtc={selectedIsEtc}/><NotionRunMirrorPanel key={"notion-mirror:"+workspaceId+":"+selected.id+":"+actor} workspaceId={workspaceId} runId={selected.id} workspaceRole={chosenWorkspace?.role} canAdminIntegrations={canAdminIntegrations}/><NotionNotesPanel key={"notion-notes:"+workspaceId+":"+selected.id+":"+actor} workspaceId={workspaceId} runId={selected.id} workspaceRole={chosenWorkspace?.role} canAdminIntegrations={canAdminIntegrations} actorId={actor}/>{comparePeer&&<div className="comparison"><h3>Compare runs</h3><label className="comparison-select">Comparison run<select aria-label="Comparison run" value={comparePeer.id} onChange={event=>{setComparisonRunId(event.target.value);setComparisonVerdict(null);setSourceDiff("");setCompareOpen(false);}}>{comparisonCandidates.map(run=><option key={run.id} value={run.id}>{experiments.find(item=>item.id===run.experiment_id)?.name||run.experiment_id} · {run.id.slice(0,12)}</option>)}</select></label>{comparisonVerdict&&<p className={comparisonVerdict.comparable?"comparison-ok":"muted"}>{comparisonVerdict.comparable?"Comparable · ":"Not comparable · "}{String(comparisonVerdict.reason)} · source {comparisonVerdict.source_changed?"changed":"same"}, config {comparisonVerdict.config_changed?"changed":"same"}, helpers {comparisonVerdict.helpers_changed?"changed":"same"}</p>}{comparable&&selected.primary_metric_value!=null&&comparePeer.primary_metric_value!=null&&<p>{selected.primary_metric_name}: {comparePeer.primary_metric_value.toPrecision(6)} → {selected.primary_metric_value.toPrecision(6)} <small>Δ {(selected.primary_metric_value-comparePeer.primary_metric_value).toPrecision(5)} (raw difference)</small></p>}<button className="button mini subtle" disabled={diffPending} aria-busy={diffPending} onClick={()=>void showSourceDiff()}>{diffPending?"Loading diff…":"View source, helper and config diff"}</button></div>}{compareOpen&&<div className="preview"><div><strong>Code/config diff · {comparePeer?.id.slice(0,12)} → {selected.id.slice(0,12)}</strong><button className="icon-button" onClick={()=>setCompareOpen(false)} aria-label="Close source diff">×</button></div><pre>{sourceDiff}</pre></div>}<h3>Artifacts <small>verified files</small></h3>{visibleArtifacts.map(a=><div className="artifact" key={a.id}><span>{a.kind}</span>{a.kind==="bundle"?<code>SHA {a.sha256.slice(0,12)}</code>:<><button className="artifact-link" disabled={previewPendingId===a.id} aria-busy={previewPendingId===a.id} onClick={()=>void previewArtifact(a)}>{previewPendingId===a.id?"Loading preview…":a.relative_path}</button><a href={`${API}${base}/runs/${selectedRun}/artifacts/${a.id}/content`} download aria-label={`Download ${a.kind}`}>↓</a></>}<small>{(a.size_bytes/1024).toFixed(1)} KB · {a.sha256.slice(0,12)}</small></div>)}{technicalArtifacts.length>0&&<details className="pinned-files"><summary>Pinned implementation and integrity files · {technicalArtifacts.length}</summary>{technicalArtifacts.map(a=><div className="artifact" key={a.id}><button className="artifact-link" disabled={previewPendingId===a.id} aria-busy={previewPendingId===a.id} onClick={()=>void previewArtifact(a)}>{previewPendingId===a.id?"Loading preview…":a.relative_path}</button><small>SHA {a.sha256.slice(0,12)} · {(a.size_bytes/1024).toFixed(1)} KB</small></div>)}</details>}{!artifacts.length&&<span className="muted">Artifacts appear after bundle creation.</span>}{artifactPreview&&<div className="preview"><div><strong>{artifactPreview.name}</strong><button className="icon-button" onClick={()=>setArtifactPreview(null)} aria-label="Close preview">×</button></div><pre>{artifactPreview.text}</pre></div>}
          <h3>Run specification</h3><div className="spec-context"><span>Recipe</span><code>{String((selected.spec_snapshot?.execution_spec as Record<string,unknown>|undefined)?.recipe||"—")}</code><span>Source SHA</span><code>{String((selected.spec_snapshot?.execution_spec as Record<string,unknown>|undefined)?.source_sha256||"—")}</code><span>Validation</span><code>{experiments.find(e=>e.id===selected.experiment_id)?.validation_scope||"—"}</code></div><h3>Timeline</h3>{timeline.map(ev=><div className="timeline-row" key={ev.sequence}><span>{time(ev.created_at)}</span><strong>{ev.event_type.replaceAll("."," ")}</strong></div>)}</div><div><details open={logsOpen} onToggle={e=>setLogsOpen(e.currentTarget.open)}><summary>Logs · {logs.length} entries <small>new entries poll every 3 seconds while visible</small></summary>{logGap!==null&&<div className="alert warning">Earlier log output was pruned from local retention; visible history begins at sequence {logGap}.</div>}<pre className="log-view">{logs.slice(-100).map(l=>`[${time(l.created_at)}] ${l.level} ${l.text}`).join("\n")||"No log output recorded yet."}</pre></details><h3>Run notes</h3>{selected.notes?.split("\n").filter(Boolean).map((line,i)=><div className="comment" key={i}><span>Saved note {i+1}</span><p>{line}</p></div>)}<form className="comment-form" onSubmit={addNote}><input aria-label="Add run note" value={note} onChange={e=>setNote(e.target.value)} placeholder="Add a run note" required/><button className="button subtle" disabled={busy||!canCancelOwn}>Add note</button></form><h3>Comments</h3>{comments.map((c,i)=><div className="comment" key={i}><span>{c.author_id} · {time(c.created_at)}</span><p>{c.body}</p></div>)}<form className="comment-form" onSubmit={addComment}><input aria-label="Add comment" value={commentDraft} onChange={e=>setCommentDraft(e.target.value)} placeholder="Add a workspace comment" required/><button className="button subtle" disabled={busy||!canCancelOwn}>Comment</button></form></div></div>
        </section>}
        </>:<section className="panel resource-panel"><div className="panel-head"><div><div className="eyebrow">PINNED WORKSPACE SPECIFICATION</div><h2>{resourceTab[0].toUpperCase()+resourceTab.slice(1)}</h2></div><span className="pill local">Saved locally</span></div><p className="intro">Copied into each new immutable run bundle. Edits apply to future runs only.</p><form onSubmit={saveConfig}><label className="resource-editor">{resourceTab.toUpperCase()}<textarea spellCheck={false} rows={18} readOnly={!canWriteWorkload} value={resourceText[resourceTab]} onChange={e=>{resourceDirtyRef.current=true;setResourceText(old=>({...old,[resourceTab]:e.target.value}));setResourceDirty(true);}}/><small>Enter a JSON object. Data files must be in the approved workspace data directory and will be hash pinned.</small></label><button className="button primary" disabled={busy||!resourceDirty||!canWriteWorkload}>Save {resourceTab}</button></form><div className="callout"><strong>Local execution limits</strong><span>CPU recipes only. Training sample is synthetic and clearly labeled; no competition metric is inferred from it.</span></div></section>}
      </>}
      {section==="Resources"&&<WorkspaceAccountsPanel key={workspaceId} workspaceId={workspaceId} workspaceName={label} canAdmin={Boolean(scopedCaps?.can_admin_accounts)} payload={scoped} lastGood={scopedLastGood.current} loading={scopedLoading} error={scopedError} onRefresh={refreshScoped} onClearError={clearScopedError} onGrant={grantScopedAccount} onRevoke={revokeScopedAccount} grantCandidates={grantCandidates}/>}
      {section==="Resources"&&!machineOwner&&<p className="muted">Global account inventory, discovery and refresh are coordinator-only. Only this workspace's granted accounts are shown above.</p>}
      {section==="Resources"&&machineOwner&&<section className="panel resource-panel"><div className="panel-head"><div><div className="eyebrow">ACCOUNTS & PROVIDERS</div><h2>Connections</h2></div><button className="button subtle" onClick={()=>void refreshCachedAccounts()}>Refresh cached view</button></div><p className="intro">Account and session rows are cached locally. Refresh quota and active sessions makes one explicit, bounded Kaggle read; an active-session snapshot never proves a run stopped.</p>{(accountError||discoveryError)&&<div className="alert error" role="alert">{accountError||discoveryError}</div>}<div className="account-grid">{accounts.length?accounts.map(account=>{const job=refreshJobs[account.account_ref],refreshing=Boolean(accountBusy[account.account_ref]||job?.state==="pending"||job?.state==="running");return <article className="account-card" key={account.account_ref}><div className="provider-mark" aria-hidden="true">K</div><div><strong>{account.alias}{account.username?` · ${account.username}`:""}</strong><small>{account.account_ref} · {account.credential_present?"registered token file present":"registered token file missing"}</small><small>{account.required_action||account.refresh_detail||(account.identity_verified?"Identity verified":"Identity has not been verified.")}</small>{account.quota&&Object.entries(account.quota).map(([kind,q])=><small key={kind}>{kind.toUpperCase()} quota · {q.remaining_h.toFixed(1)}h remaining of {q.total_h.toFixed(1)}h · {q.used_h.toFixed(1)}h used</small>)}{account.quota_stale&&<small role="status">Last quota snapshot is stale; refresh to check again.</small>}{account.stale&&<small role="status">Cached snapshot is stale · {account.discovery_error||"local registry could not be checked"}</small>}{account.sessions_stale&&<small role="status">Active-session snapshot is stale; refresh to check again.</small>}{account.sessions_error&&<small role="status">{account.sessions_error}</small>}{account.sessions_observed_at&&<small>Sessions observed {time(account.sessions_observed_at)} · {account.session_count??account.sessions?.length??0} listed active</small>}{account.sessions?.map(session=><small key={session.session_id}>Listed active · session {session.session_id} · kernel {session.kernel_id} v{session.version} · {session.type} · {session.accelerator}</small>)}{account.observed_at&&<small>Account refreshed {time(account.observed_at)}</small>}{job&&<small role="status">Account refresh {job.state}{job.error?` · ${job.error}`:""}</small>}</div><span className={`pill ${account.stale?"unavailable":account.identity_verified?"local":"waiting"}`}>{accountStateLabel(account.state,Boolean(account.stale))}</span><button className="button mini" disabled={refreshing} onClick={()=>void requestAccountRefresh(account.account_ref)}>{refreshing?"Refreshing…":"Refresh quota + sessions"}</button></article>}):<div className="empty-state"><strong>No registered Kaggle accounts</strong><span>Use the existing legacy account setup flow to register credentials. This interface does not create or display tokens.</span></div>}</div><div className="callout"><strong>External execution is disabled</strong><span>Local jobs use the single SQLite coordinator. Kaggle launch is available only when the local owner policy is ready; this screen never submits or cancels a notebook.</span></div></section>}
      {section==="Settings"&&<section className="settings-grid"><WorkspaceHealthPanel workspaceId={workspaceId} onOpenConnections={()=>setSection("Resources")} onOpenRuns={()=>setSection("Experiments")}/><div className="panel"><div className="eyebrow">COORDINATOR</div><h2>Local runtime</h2><div className="setting-line"><span>Mode</span><strong>{identity?.mode||"Unknown"}</strong></div><div className="setting-line"><span>Identity</span><strong>{identity?.id||"—"}</strong></div><div className="setting-line"><span>Workspace</span><strong>{label}</strong></div><div className="setting-line"><span>Storage</span><strong>SQLite · workspace file</strong></div><div className="setting-line"><span>Polling</span><strong>3s active · 10s idle</strong></div></div><div className="panel"><div className="eyebrow">CONNECTIONS</div><h2>Server-reported readiness</h2><p className="intro">Local CPU recipes stay available locally. Kaggle readiness below is what the server reports for this workspace's granted accounts and the configured coordinator policy; quota refresh is explicit and bounded.</p><div className="setting-line"><span>Local notebook environment</span><span className="pill local">Available</span></div><div className="setting-line"><span>Kaggle / GPU</span>{anyScopedReady?<span className="pill available">Granted account ready</span>:<span className="pill waiting">{scopedCaps?.can_launch_kaggle?"No granted account is launch-ready right now":"No granted account in this workspace"}</span>}</div><div className="setting-line"><span>Agent profile</span>{!runtimeKnown?<span className="pill waiting">Descriptor unavailable · refresh</span>:runtimeConfigured?<span className="pill available">{runtime.profile} · cap {runtime.max_minutes} min / {runtime.max_repairs} repairs{runtime.owner_allowed?"":" · coordinator owner only"}</span>:<span className="pill waiting">{runtime.configured?"Descriptor not usable · refresh":runtime.unavailable_reason==="not_resolved"?"Enabled · no executable resolved":"Not enabled"}</span>}</div></div><div className="panel"><div className="eyebrow">WORKSPACE</div><h2>Switch or create</h2><div className="workspace-list">{workspaces.map(ws=><button className={workspaceId===ws.id?"selected":""} key={ws.id} onClick={()=>selectWorkspace(ws.id)}><span><strong>{ws.name}</strong><small>{ws.slug}</small></span><span>{workspaceId===ws.id?"Selected":"Open →"}</span></button>)}</div><form className="inline-form create-workspace" onSubmit={createWorkspace}><input aria-label="Workspace name" required placeholder="Name" value={wsName} onChange={e=>setWsName(e.target.value)}/><input aria-label="Workspace slug" required pattern="[a-z0-9]+(-[a-z0-9]+)*" placeholder="slug" value={wsSlug} onChange={e=>setWsSlug(e.target.value)}/><button className="button primary">Create</button></form></div></section>}
      </>}
      <footer className="footer">Local workbench <span aria-hidden="true">·</span> Cached reads are local; quota refresh contacts Kaggle <span aria-hidden="true">·</span> <a href={`${API}/docs`} target="_blank" rel="noreferrer">API docs</a></footer>
    </main>
  </div>;
}
