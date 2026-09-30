export const API = (import.meta.env.VITE_API_BASE || "http://127.0.0.1:8780").replace(/\/$/, "");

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

export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(API + path, {
    ...init,
    headers: {"Content-Type": "application/json", ...(init?.headers || {})},
  });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.detail || body.error || `HTTP ${response.status}`);
  return body as T;
}

export function eventSocket(workspaceId: string): WebSocket {
  const wsBase = API.replace(/^http:/, "ws:").replace(/^https:/, "wss:");
  return new WebSocket(`${wsBase}/v1/events/ws?workspace_id=${encodeURIComponent(workspaceId)}`);
}
