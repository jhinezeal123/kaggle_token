export const API = (import.meta.env.VITE_API_BASE || (import.meta.env.DEV ? "http://127.0.0.1:8780" : window.location.origin)).replace(/\/$/, "");
let csrf: string | null = null;
export function setCSRF(token: string | null) { csrf = token; }
export function workspacePath(id: string) { return `/v1/workspaces/${encodeURIComponent(id)}`; }

export type Workspace = {
  id: string; name: string; slug: string; description: string;
};

export type Experiment = {
  id: string; workspace_id: string; name: string; change_summary: string;
  validation_scope: string; dataset_version?: string | null; status: string;
};

export type Run = {
  id: string; workspace_id: string; experiment_id: string; provider: string;
  account_ref?: string | null; accelerator?: string | null; requested_by: string;
  status: string; progress?: number | null; eta_seconds?: number | null;
  primary_metric_name?: string | null; primary_metric_value?: number | null;
  metrics: Record<string, number>; notes: string; error_message?: string | null;
  created_at: string; started_at?: string | null; finished_at?: string | null;
};

export type Provider = {
  name: string;
  accounts: Array<{ account_ref: string; display_name: string; available: boolean; metadata: Record<string, unknown> }>;
  error?: string | null;
};

export class ApiError extends Error {
  constructor(message: string, readonly status: number) { super(message); }
}

export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 30000);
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
    if (controller.signal.aborted) throw new Error("Request timed out after 30 seconds. Refresh to check whether it completed before retrying.");
    if (error instanceof TypeError) throw new Error("Cannot reach the API. Check that the server is running and try Refresh.");
    throw error;
  } finally { clearTimeout(timeout); }
}

export function eventStream(workspaceId: string): EventSource {
  return new EventSource(API + workspacePath(workspaceId) + "/events/stream", {withCredentials: true});
}
