import {FormEvent, useEffect, useMemo, useRef, useState} from "react";
import {API, ApiError, eventStream, Experiment, request, Run, setCSRF, Workspace, workspacePath} from "./api";

const ACTIVE_RUN_STATUSES = ["QUEUED", "STARTING", "SUBMISSION_UNCERTAIN", "RUNNING", "CANCEL_REQUESTED"];

function eta(seconds?: number | null) {
  if (seconds == null) return "ETA —";
  const m = Math.ceil(seconds / 60);
  return m < 60 ? `ETA ${m}m` : `ETA ${Math.floor(m / 60)}h ${m % 60}m`;
}

function RunCard({run, experiment, refresh}: {run: Run; experiment?: Experiment; refresh: () => void}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const active = ACTIVE_RUN_STATUSES.includes(run.status);
  async function cancel() {
    setBusy(true); setError("");
    try {
      await request(`${workspacePath(run.workspace_id)}/runs/${run.id}/cancel`, {method: "POST"});
      refresh();
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  }
  return <article className="run-card">
    <div className="run-head">
      <div>
        <div className="eyebrow">{run.id.slice(0, 12)}</div>
        <h3>{experiment?.name || run.experiment_id}</h3>
      </div>
      <span className={`status status-${run.status.toLowerCase()}`}>{run.status}</span>
    </div>
    <p className="idea">{experiment?.change_summary || "No change summary yet"}</p>
    <div className="progress"><span style={{width: `${Math.round((run.progress || 0) * 100)}%`}} /></div>
    <div className="stats">
      <span>{run.progress == null ? "progress —" : `${Math.round(run.progress * 100)}%`}</span>
      <span>{eta(run.eta_seconds)}</span>
      <span>{run.primary_metric_name ? `${run.primary_metric_name} ${run.primary_metric_value?.toFixed(5) ?? "—"}` : "metric —"}</span>
    </div>
    <div className="meta">
      <span>{run.provider} / {run.account_ref || "auto"} / {run.accelerator || "default"}</span>
      <span>by {run.requested_by}</span>
      <span>validation: {experiment?.validation_scope || "—"}</span>
    </div>
    {run.notes && <div className="note">{run.notes}</div>}
    {run.error_message && <div className="error-inline">{run.error_message}</div>}
    {run.status === "SUBMISSION_UNCERTAIN" && <div className="warning-inline" role="status">
      Check this exact provider submission before retrying or requesting cancellation.
    </div>}
    {error && <div className="error-inline" role="alert">{error}</div>}
    {active && run.status !== "SUBMISSION_UNCERTAIN" && <button className="secondary danger" disabled={busy || run.status === "CANCEL_REQUESTED"} onClick={cancel}>{busy ? "Requesting…" : run.status === "CANCEL_REQUESTED" ? "Awaiting confirmation" : "Cancel"}</button>}
  </article>;
}

export default function App() {
  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const [workspaceId, setWorkspaceId] = useState("");
  const [runs, setRuns] = useState<Run[]>([]);
  const [experiments, setExperiments] = useState<Experiment[]>([]);
  const [page, setPage] = useState("overview");
  const [mode, setMode] = useState("");
  const [workspaceName, setWorkspaceName] = useState("");
  const [workspaceSlug, setWorkspaceSlug] = useState("");
  const [creating, setCreating] = useState(false);
  const [refreshing, setRefreshing] = useState(true);
  const [loadingWorkspace, setLoadingWorkspace] = useState(false);
  const [signInRequired, setSignInRequired] = useState(false);
  const currentWorkspace = useRef(workspaceId);
  currentWorkspace.current = workspaceId;
  const [error, setError] = useState("");

  const expMap = useMemo(() => new Map(experiments.map(x => [x.id, x])), [experiments]);

  async function loadBase() {
    try {
      const identity = await request<{id: string; csrf_token: string | null; mode: string}>("/v1/me");
      setCSRF(identity.csrf_token); setMode(identity.mode); setSignInRequired(false);
      const ws = await request<Workspace[]>("/v1/workspaces");
      setWorkspaces(ws);
      const selected = ws.some(w => w.id === currentWorkspace.current) ? currentWorkspace.current : ws[0]?.id || "";
      setWorkspaceId(selected);
      return selected;
    } catch (e) {
      setSignInRequired(e instanceof ApiError && e.status === 401);
      setError((e as Error).message);
      return "";
    }
  }

  async function refreshAll() {
    setRefreshing(true); setError("");
    try { const selected = await loadBase(); if (selected) await refreshWorkspace(selected); }
    finally { setRefreshing(false); }
  }

  async function createWorkspace(e: FormEvent) {
    e.preventDefault(); setCreating(true); setError("");
    try {
      const workspace = await request<Workspace>("/v1/workspaces", {method: "POST", body: JSON.stringify({name: workspaceName, slug: workspaceSlug})});
      setWorkspaces(current => [...current, workspace]); setWorkspaceId(workspace.id);
      setWorkspaceName(""); setWorkspaceSlug("");
    } catch (e) { setError((e as Error).message); }
    finally { setCreating(false); }
  }

  async function refreshWorkspace(id = workspaceId) {
    if (!id) return;
    try {
      const [r, e] = await Promise.all([
        request<Run[]>(`${workspacePath(id)}/runs`),
        request<Experiment[]>(`${workspacePath(id)}/experiments`),
      ]);
      if (currentWorkspace.current === id) { setRuns(r); setExperiments(e); }
    } catch (e) { if (currentWorkspace.current === id) setError((e as Error).message); }
  }

  useEffect(() => { refreshAll(); }, []);
  useEffect(() => {
    if (!workspaceId) return;
    setRuns([]); setExperiments([]); setLoadingWorkspace(true);
    refreshWorkspace(workspaceId).finally(() => {if (currentWorkspace.current === workspaceId) setLoadingWorkspace(false);});
    const stream = eventStream(workspaceId);
    let timer: ReturnType<typeof setTimeout> | undefined;
    stream.addEventListener("update", () => {
      if (timer) clearTimeout(timer);
      timer = setTimeout(() => refreshWorkspace(workspaceId), 250);
    });
    const fallback = setInterval(() => {if (stream.readyState !== EventSource.OPEN) refreshWorkspace(workspaceId);}, 10000);
    return () => {stream.close(); clearTimeout(timer); clearInterval(fallback);};
  }, [workspaceId]);

  const active = runs.filter(r => ACTIVE_RUN_STATUSES.includes(r.status));
  const history = runs.filter(r => !active.includes(r));

  return <div className="shell">
    <aside>
      <div className="brand">AI LAB <small>preview</small></div>
      <nav>
        <button className={`nav ${page === "overview" ? "active" : ""}`} onClick={() => setPage("overview")}>Overview</button>
        <button className={`nav ${page === "experiments" ? "active" : ""}`} onClick={() => setPage("experiments")}>Experiments</button>
      </nav>
      <div className="compute">
        <div className="section-title">Session</div>
        <p>{mode === "local" ? "Local single-user" : mode === "github" ? "GitHub team" : signInRequired ? "Sign-in required" : "Connecting…"}</p>
      </div>
    </aside>

    <main>
      <header>
        <div>
          <div className="eyebrow">WORKSPACE</div>
          <select aria-label="Workspace" value={workspaceId} disabled={refreshing || !workspaces.length} onChange={e => setWorkspaceId(e.target.value)}>
            <option value="">Select workspace</option>
            {workspaces.map(w => <option key={w.id} value={w.id}>{w.name}</option>)}
          </select>
        </div>
        <button className="secondary" disabled={refreshing} onClick={refreshAll}>{refreshing ? "Refreshing…" : "Refresh"}</button>
      </header>

      <form className="command" onSubmit={createWorkspace} aria-label="Create workspace">
        <div><label htmlFor="workspace-name">New workspace</label><input id="workspace-name" required value={workspaceName} onChange={e => setWorkspaceName(e.target.value)} placeholder="Competition name" /></div>
        <div><label htmlFor="workspace-slug">Slug</label><input id="workspace-slug" required pattern="[a-z0-9]+(-[a-z0-9]+)*" value={workspaceSlug} onChange={e => setWorkspaceSlug(e.target.value)} placeholder="competition-name" /></div>
        <button disabled={creating || !mode}>{creating ? "Creating database…" : "Create workspace"}</button>
      </form>
      <p className="note">Create workspaces and inspect saved history. Automatic execution is awaiting compute and agent setup.</p>
      {signInRequired && <p><a className="signin" href={`${API}/auth/github/start`}>Sign in with GitHub</a></p>}

      {error && <div className="error" role="alert"><b>Action failed</b><span>{error}</span><button aria-label="Dismiss error" onClick={() => setError("")}>×</button></div>}
      {(refreshing || loadingWorkspace) && <p role="status">Loading workspace history…</p>}

      {!workspaces.length && !refreshing && !signInRequired && !error && <section className="empty">
        <h2>No workspace yet</h2>
        <p>Create a workspace above. Its history is stored in a separate local SQLite file.</p>
      </section>}

      {page === "experiments" ? <section><h2>Experiments</h2><div className="cards">{experiments.map(exp => <article className="run-card" key={exp.id}><h3>{exp.name}</h3><p>{exp.change_summary}</p><p className="meta">{exp.validation_scope} · {exp.dataset_version || "dataset unspecified"} · {exp.status}</p></article>)}</div>{!experiments.length && <div className="empty-line">No experiments in this workspace.</div>}</section> : <><section>
        <div className="section-row"><h2>Running now</h2><span>{active.length} active</span></div>
        <div className="cards">
          {active.map(r => <RunCard key={r.id} run={r} experiment={expMap.get(r.experiment_id)} refresh={() => refreshWorkspace()} />)}
          {!active.length && <div className="empty-line">No active runs.</div>}
        </div>
      </section>

      <section>
        <div className="section-row"><h2>Recent history</h2><span>{history.length} runs</span></div>
        <div className="cards compact">
          {history.slice(0, 12).map(r => <RunCard key={r.id} run={r} experiment={expMap.get(r.experiment_id)} refresh={() => refreshWorkspace()} />)}
        </div>
      </section>
      </>}
    </main>
  </div>;
}
