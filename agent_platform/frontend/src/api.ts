export const API = (import.meta.env.VITE_API_BASE || (import.meta.env.DEV ? "http://127.0.0.1:8780" : window.location.origin)).replace(/\/$/, "");
let csrf: string | null = null;
export function setCSRF(token: string | null) { csrf = token; }
export function workspacePath(id: string) { return `/v1/workspaces/${encodeURIComponent(id)}`; }

export type Workspace = {
  id: string; name: string; slug: string; description: string; role:"owner"|"member"|"viewer";
};

export type Experiment = {
  id: string; workspace_id: string; name: string; objective: string; change_summary: string;
  validation_scope: string; dataset_version?: string | null; status: string;
  config: Record<string, unknown>;
};

export type Run = {
  id: string; workspace_id: string; experiment_id: string; provider: string;
  account_ref?: string | null; accelerator?: string | null; requested_by: string;
  status: string; progress?: number | null; eta_seconds?: number | null;
  primary_metric_name?: string | null; primary_metric_value?: number | null;
  metrics: Record<string, number>; notes: string; error_message?: string | null;
  created_at: string; started_at?: string | null; finished_at?: string | null;
  spec_snapshot?: Record<string, unknown>;
  // Persisted launch intent key. Present on the run row and used to reconcile an accepted
  // proposal approval after a reload instead of opening a second launch intent.
  request_key?: string | null;
};

// Evidence block the server stores on a saved proposal report. These are the only proposal
// facts the API exposes: the reviewed diff bytes are not addressable through any endpoint,
// so the UI shows pins and hashes and never claims the user read the code.
export type ProposalEvidence = {
  code_check?: string; source_validation?: string; source_executed?: boolean;
  runtime_verified?: boolean; measured_run_id?: string | null; metrics_available?: boolean;
};

export type ProposalReport = {
  comparability?: string; diff_sha256?: string; official_score?: boolean | null;
  evidence?: ProposalEvidence;
};

export type ProposalRequestDetail = {
  created_by?: string; autonomy?: string; baseline_id?: string; metrics_allowed?: boolean;
  evaluation?: Record<string, unknown> | null; data_spec?: Record<string, unknown>;
  diff_sha256?: string; files?: string[]; report?: ProposalReport;
};

export type TrackingSnapshot = {
  local_run_id:string;
  status:"UNBOUND"|"IDLE"|"QUEUED"|"RUNNING"|"READY"|"ERROR";
  reader_readiness:"DISABLED"|"CREDENTIALS_MISSING"|"SDK_MISSING"|"SDK_VERSION_MISMATCH"|"READY";
  binding:null|{local_run_id:string;entity:string;project:string;remote_run_id:string;bound_by:string;created_at:string};
  history_traversed_end?:number;history_complete?:boolean;history_truncated?:boolean;
  history_metric_keys?:string[];history_metric_keys_truncated?:boolean;
  summary_truncated?:boolean;artifacts_truncated?:boolean;artifact_has_more?:boolean;
  last_attempt_at?:string|null;last_success_at?:string|null;error_category?:string|null;
  summary:Array<{key:string;value:number}>;
  history:Array<{key:string;step:number;value:number}>;
  artifacts:Array<{remote_artifact_id:string;artifact_type:string|null;name:string|null;version:string|null;
    state:string|null;size_bytes:number|null;digest:string|null;created_at:string|null}>;
};

export type TrackingHistoryPage = {
  metric_key:string;items:Array<{step:number;value:number}>;has_more:boolean;next_before_step:number|null;
};
export type TrackingRefreshJob = {job_id:string;status:"pending"|"running";reused:boolean};

export type NotionWorkspaceStatus = {
  enabled:boolean;binding_version:number;parent_page_id:string|null;collection_state:string;
  database_url:string|null;collection_job_id:string|null;sync_state:string;sync_job_id:string|null;
  desired_sync_version:number;acknowledged_sync_version:number;pending:boolean;
  last_sync_at:string|null;error_category:string|null;required_action:string|null;job_id?:string|null;
};
export type NotionRunStatus = {
  run_id:string;status:"DISABLED"|"UNMAPPED"|"STALE_BINDING"|"UNCERTAIN"|"PENDING"|"SYNCED"|"WAITING_USER"|"ERROR"|"RUNNING";
  enabled:boolean;binding_version:number;mirror_binding_version:number|null;collection_state:string;
  collection_url:string|null;page_id:string|null;page_url:string|null;current_run_version:number;
  desired_version:number|null;acknowledged_version:number|null;pending:boolean;create_state:string|null;
  last_sync_at:string|null;error_category:string|null;required_action:string|null;
};

/**
 * Cached imported team notes for one run: exactly the fields the API allowlists. No digest,
 * raw provider body, page URL or credential is addressable through this type.
 *
 * `observed_at` is the time of the **latest attempt** (complete or partial), never the time the
 * accepted text was imported; `notes_author` is always "unknown" and `page_editor_id` is the
 * page editor, not the notes author.
 */
export type NotionNotesStatus = {
  run_id:string|null; state:"OFF"|"PENDING"|"RUNNING"|"IMPORTED"|"STALE"|"WAITING_USER"|"ERROR";
  enabled:boolean; binding_version:number|null; remote_page_id:string|null;
  current_revision:number|null; current_source:"text"|"empty"|"diagnostic"|null;
  current_complete:boolean|null; current_truncated:boolean;
  current_text:string|null; current_chars:number|null;
  partial_revision:number|null; partial_reason:string|null; partial_text:string|null;
  observed_at:string|null; page_last_edited_time:string|null; page_editor_id:string|null;
  notes_author:string|null; platform_changed_since_observation:boolean|null;
  conflict:Record<string,unknown>|null; error_category:string|null; required_action:string|null;
  updated_at:string|null; job_id?:string|null;
};
export type NotionNotesRevision = {
  revision:number; source:"text"|"empty"|"diagnostic"; complete:boolean; truncated:boolean;
  text:string; text_chars:number; mentions:number; partial_reason:string|null;
  observed_at:string; page_last_edited_time:string|null; page_editor_id:string|null;
};
export type NotionNotesHistory = {
  run_id:string|null; after_revision:number; limit:number; revisions:NotionNotesRevision[];
};

/** Scope signal plus the shared request bound; an absent signal keeps the client's own timeout. */
function notesInit(signal?:AbortSignal):RequestInit|undefined {
  return signal?{signal:AbortSignal.any([signal,AbortSignal.timeout(30_000)])}:undefined;
}
export function notionNotesStatus(workspaceId:string, runId:string, signal?:AbortSignal) {
  return request<NotionNotesStatus>(
    `${workspacePath(workspaceId)}/runs/${encodeURIComponent(runId)}/notion/notes`, notesInit(signal));
}
export function notionNotesHistory(workspaceId:string, runId:string, afterRevision=0, limit=20, signal?:AbortSignal) {
  return request<NotionNotesHistory>(
    `${workspacePath(workspaceId)}/runs/${encodeURIComponent(runId)}/notion/notes/history`
    +`?after_revision=${afterRevision}&limit=${limit}`, notesInit(signal));
}
export function refreshNotionNotes(workspaceId:string, runId:string, signal?:AbortSignal) {
  return request<NotionNotesStatus>(
    `${workspacePath(workspaceId)}/runs/${encodeURIComponent(runId)}/notion/notes/refresh`,
    {method:"POST", ...notesInit(signal)});
}

export type KaggleAccount = {
  account_ref:string; provider:"kaggle"; alias:string; username:string|null; credential_present:boolean;
  identity_verified:boolean; state:string; observed_at?:string|null; required_action?:string;
  refresh_detail?:string; capabilities?:Record<string,string>; quota?:Record<string,{used_h:number;remaining_h:number;total_h:number}>; quota_stale?:boolean; quota_error?:string; stale?:boolean; discovery_error?:string;
  sessions?:Array<{kernel_id:number;session_id:number;version:number;type:string;accelerator:string;source_type:string;observed_state:"LISTED_ACTIVE"}>;
  session_count?:number;sessions_observed_at?:string|null;sessions_stale?:boolean;sessions_error?:string;
};
export type AccountRefreshJob = {id:string;account_ref:string;state:string;error?:string|null;updated_at:string};

/**
 * This actor's own member-local connector state, exactly as Platform.member_status projects it
 * (bootstrap.py:534-536). A pure read: it resolves no runtime, probes nothing, starts nothing and
 * writes nothing. `connected` is the caller's own last-seen mark inside a short fixed window, so a
 * coordinator restart honestly reports not connected rather than guessing.
 */
export type MemberCliStatus = {
  enabled:boolean; profile:string; last_seen:string|null; connected:boolean;
  max_minutes:number; max_repairs:number; hint:string;
};

export type WorkspaceHealth = {
  workspace_id:string;checked_at:string;
  coordinator:{status:string;running:boolean;last_successful_tick_at:string|null;last_failure_at:string|null;
    last_failure_category:string|null;consecutive_failures:number;stale_after_seconds:number};
  member_cli?:MemberCliStatus;
  jobs:Record<"pending"|"running"|"done"|"failed",number>;
  accounts:{status:string;reason?:string;discovery_state?:string;discovery_error?:string|null;account_count?:number;
    stale_account_count?:number;quota_stale_count?:number;sessions_stale_count?:number;observed_snapshot_count?:number;
    oldest_observed_at?:string|null;newest_observed_at?:string|null;refresh_jobs?:{
      sample_limit:number;sampled_count:number;counts_by_state:Record<"pending"|"running"|"done"|"failed",number>;
      recent_failures:Array<{updated_at:string|null;reason:string}>};};
};

export type Provider = {
  name: string;
  accounts: Array<{ account_ref: string; display_name: string; available: boolean; metadata: Record<string, unknown> }>;
  error?: string | null;
};

export class ApiError extends Error {
  constructor(message: string, readonly status: number) { super(message); }
}

export type MeCapabilities = {can_admin_accounts:boolean; can_create_workspace:boolean; member_cli_enabled?:boolean};

/**
 * The one local agent runtime the coordinator resolved at startup, exactly as `/v1/me` reports it.
 * Plain data only: an identifier, its kind, whether an executable resolved, whether this actor may
 * spend it, and the caps the composed research service actually enforces. No path, argv, model,
 * environment value, token, cookie or session is addressable through this type.
 */
export type RuntimeDescriptor = {
  profile:string|null; kind:"cli"|null; configured:boolean; owner_allowed:boolean;
  max_minutes:number|null; max_repairs:number|null;
  unavailable_reason:"disabled"|"not_resolved"|null;
};

/** Server authorization for the selected workspace. Authorization only: never readiness. */
export type WorkspaceCapabilities = {
  can_admin_accounts:boolean; can_admin_integrations:boolean; can_run_local:boolean;
  can_use_local_agent:boolean; can_create_workspace:boolean; can_launch_kaggle:boolean;
  can_edit_workload:boolean; can_cancel_own_run:boolean;
};

/** Canonical cached hours, or an explicit "not hours" label. Never guessed or unit-converted. */
export type SafeQuota =
  | {used_h:number; remaining_h:number; total_h:number}
  | {available:false; unit:"unknown"|"hours"; reason?:string};

/** Allowlisted projection of one granted account. No credential path ever reaches this type. */
export type WorkspaceAccountRow = {
  account_ref:string; provider:string; state:"ready"|"stale"|"unavailable";
  identity_verified:boolean; launch_ready:boolean; alias:string|null; username:string|null;
  observed_at:string|null; stale:boolean; quota_stale:boolean; sessions_stale:boolean;
  unavailable_reason:string|null; capabilities:string[]; quota?:Record<string,SafeQuota>;
  active_sessions?:number;
};

export type WorkspaceAccountsPayload = {
  workspace_id:string; role:"owner"|"member"|"viewer"; accounts:WorkspaceAccountRow[];
  capabilities:WorkspaceCapabilities;
};

export type WorkspaceAccountGrant = {
  workspace_id:string; account_ref:string; state:"granted"|"revoked";
  granted_by:string|null; granted_at:string|null; revoked_by:string|null; revoked_at:string|null;
  account:WorkspaceAccountRow;
};

export function workspaceAccounts(id:string) { return request<WorkspaceAccountsPayload>(`${workspacePath(id)}/accounts`); }

/**
 * The custom-Kaggle allowance for one exact account, verbatim from the adapter's own status.
 * `bounds` is the owner-settable ceiling the adapter actually enforces; it is read from the
 * response and never hardcoded here, so a future accelerator cannot be offered before its real
 * bounds exist. A missing configuration is reported as configured:false rather than guessed.
 */
export type CustomKaggleBounds = {
  max_runs:number; max_runtime_seconds:number; max_package_bytes:number;
  max_input_bytes:number; max_output_bytes:number; max_artifact_bytes?:number;
  // The devices the coordinator's own bounds cover. This is the CONFIGURATION choice list: an
  // unconfigured account has bounds (and so its device choices) before it has a saved allowance.
  accelerators?:string[];
};
export type CustomKaggleStatus = {
  configured:boolean; enabled:boolean; ready:boolean; reason:string|null;
  account_ref?:string|null; username?:string|null; identity_verified?:boolean; runtime_pinned?:boolean;
  policy_sha256?:string|null; target_python?:string|null; allowed_recipes?:string[];
  max_runs?:number; used_runs?:number; remaining_runs?:number;
  max_runtime_seconds?:number; max_package_bytes?:number; max_input_bytes?:number; max_output_bytes?:number;
  accelerator?:string|null; private?:boolean; data_scope?:string|null; bounds?:CustomKaggleBounds|null;
  // Optional list a coordinator may report when its own bounds cover more than one device. It is read
  // verbatim and never assumed: a coordinator that declares only `accelerator` offers only that one.
  accelerators?:string[];
};

/**
 * Owner-only. The GET returns the adapter's status verbatim; it never raises a raw policy document.
 * An abort signal scopes the read to the workspace and actor that asked for it, so a late answer
 * cannot become the readiness of another account.
 */
export function kaggleCustomStatus(accountRef:string, signal?:AbortSignal) {
  return request<CustomKaggleStatus>(`/v1/kaggle/custom?account_ref=${encodeURIComponent(accountRef)}`,
    signal?{signal:AbortSignal.any([signal,AbortSignal.timeout(30_000)])}:undefined);
}

/**
 * Measured facts about the runs approved from one saved request, exactly as the read-only
 * `/requests/{id}/executions` report projects them. `launched_by` is the persisted run's own
 * requester and `approved_by` is the actor frozen into the approved proposal pin; both may be
 * absent, and an absent value is shown as unrecorded rather than filled in from anything else.
 */
export type RequestExecutionAttempt = {
  run_id:string; experiment_id:string; status:string; terminal:boolean; provider:string;
  launched_by?:string|null; approved_by?:string|null;
  created_at?:string|null; started_at?:string|null; finished_at?:string|null;
  measured?:boolean; reasons?:string[];
  provenance?:{request_id?:string|null; diff_sha256?:string|null; source_sha256?:string|null; frozen?:boolean};
  scope?:{recipe?:string|null; task_subtype?:string|null; provider?:string|null; official_score?:boolean};
  comparison?:{state?:string; verdict?:unknown; reference_run_id?:string|null};
};
export type RequestExecutionReport = {
  kind?:string; workspace_id?:string;
  request?:{id?:string|null; created_by?:string|null; status?:string|null}|null;
  page?:{limit:number; returned:number; truncated:boolean; next_after?:string|null};
  attempts:RequestExecutionAttempt[];
  integrity?:{unlinked_mismatched_rows?:number; writes_performed?:boolean};
};

/** Strictly read-only. It never launches, approves, refreshes or writes anything. */
export function requestExecutions(workspaceId:string, requestId:string,
                                  options:{signal?:AbortSignal; referenceRunId?:string; after?:string; limit?:number}={}) {
  const query=new URLSearchParams();
  if(options.referenceRunId)query.set("reference_run_id",options.referenceRunId);
  if(options.after)query.set("after",options.after);
  query.set("limit",String(options.limit??5));
  return request<RequestExecutionReport>(
    `${workspacePath(workspaceId)}/requests/${encodeURIComponent(requestId)}/executions?${query}`,
    options.signal?{signal:AbortSignal.any([options.signal,AbortSignal.timeout(20_000)])}:undefined);
}

/**
 * Owner-only configuration. Both explicit confirmations travel together, so a half-authorized
 * allowance cannot be stored; the verified target Python is sent only as the adapter reported it.
 */
export type CustomKaggleConfigure = {
  account_ref:string; username:string; allowed_recipes:string[];
  enable:boolean; launch_authorized:boolean;
  max_runs:number; max_runtime_seconds:number;
  // Optional: an unknown byte ceiling is OMITTED rather than sent as 0, so the adapter's own
  // documented minimum and default apply instead of a value this page invented.
  max_package_bytes?:number; max_input_bytes?:number; max_output_bytes?:number;
  target_python?:string; accelerator?:string;
};
export function configureKaggleCustom(body:CustomKaggleConfigure) {
  return request<CustomKaggleStatus>("/v1/kaggle/custom", {method:"POST", body:JSON.stringify(body)});
}

/**
 * This caller's OWN member connector state, through the narrow membership-guarded endpoint rather
 * than the owner-facing health snapshot. Every writer may read their own readiness here, so a
 * member never needs owner-only diagnostics to find out whether their connector is seen.
 */
export function memberStatus(workspaceId:string) {
  return request<MemberCliStatus>(`${workspacePath(workspaceId)}/member-status`);
}

// Owner approval of one saved proposal. The server requires an explicit idempotency key and a
// confirmation body; a reused key with a different intent is refused, never silently replayed.
/** The exact launch target an approval spends. It is part of the approval intent, not a detail. */
export type ApprovalTarget = {provider:"local"|"kaggle"; account_ref?:string; accelerator?:string};

export function approveProposalRun(workspaceId: string, requestId: string, idempotencyKey: string, target:ApprovalTarget) {
  return request<Run>(`${workspacePath(workspaceId)}/requests/${encodeURIComponent(requestId)}/run`, {
    method: "POST",
    headers: {"Idempotency-Key": idempotencyKey},
    body: JSON.stringify({
      confirm: true, provider: target.provider,
      ...(target.provider==="kaggle"&&target.account_ref?{account_ref:target.account_ref}:{}),
      ...(target.accelerator?{accelerator:target.accelerator}:{}),
    }),
  });
}

export function grantWorkspaceAccount(id:string, accountRef:string) {
  return request<WorkspaceAccountGrant>(`${workspacePath(id)}/accounts/${encodeURIComponent(accountRef)}/grant`, {method:"POST"});
}
export function revokeWorkspaceAccount(id:string, accountRef:string) {
  return request<WorkspaceAccountGrant>(`${workspacePath(id)}/accounts/${encodeURIComponent(accountRef)}/revoke`, {method:"POST"});
}

export async function request<T>(path: string, init?: RequestInit, timeoutMs=30_000): Promise<T> {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(API + path, {
      credentials: "include", signal: controller.signal, ...init,
      headers: {"Content-Type": "application/json", ...(csrf ? {"X-AI-Lab-CSRF": csrf} : {}), ...(init?.headers || {})},
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = body.detail || body.error;
      const message = Array.isArray(detail)
        ? detail.map((item: {loc?: string[]; msg?: string}) => `${(item.loc || []).filter(x => x !== "body").join(".")}: ${item.msg || "Invalid value"}`).join("; ")
        : typeof detail === "string" ? detail : `HTTP ${response.status}`;
      throw new ApiError(message, response.status);
    }
    return body as T;
  } catch (error) {
    if (controller.signal.aborted) throw new Error(`Request timed out after ${Math.ceil(timeoutMs/1000)} seconds. Refresh to check whether it completed before retrying.`);
    if (error instanceof TypeError) throw new Error("Cannot reach the API. Check that the server is running and try Refresh.");
    throw error;
  } finally { clearTimeout(timeout); }
}
