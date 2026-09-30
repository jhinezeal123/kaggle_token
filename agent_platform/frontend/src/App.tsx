import {FormEvent, useEffect, useMemo, useState} from "react";
import {eventSocket, Experiment, Provider, request, Run, Workspace} from "./api";

function eta(seconds?: number | null) {
  if (seconds == null) return "ETA —";
  const m = Math.ceil(seconds / 60);
  return m < 60 ? `ETA ${m}m` : `ETA ${Math.floor(m / 60)}h ${m % 60}m`;
}

function RunCard({run, experiment, refresh}: {run: Run; experiment?: Experiment; refresh: () => void}) {
  const active = ["QUEUED", "STARTING", "RUNNING", "CANCEL_REQUESTED"].includes(run.status);
  async function cancel() {
    await request(`/v1/runs/${run.id}/cancel`, {
      method: "POST", body: JSON.stringify({actor_id: "ui-user"})
    });
    refresh();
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
    {active && <button className="secondary danger" onClick={cancel}>Cancel</button>}
  </article>;
}

export default function App() {
  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const [workspaceId, setWorkspaceId] = useState("");
  const [runs, setRuns] = useState<Run[]>([]);
  const [experiments, setExperiments] = useState<Experiment[]>([]);
  const [providers, setProviders] = useState<Provider[]>([]);
  const [command, setCommand] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const expMap = useMemo(() => new Map(experiments.map(x => [x.id, x])), [experiments]);

  async function loadBase() {
    try {
      const [ws, compute] = await Promise.all([
        request<Workspace[]>("/v1/workspaces"),
        request<Provider[]>("/v1/compute/providers"),
      ]);
      setWorkspaces(ws); setProviders(compute);
      if (!workspaceId && ws[0]) setWorkspaceId(ws[0].id);
    } catch (e) { setError((e as Error).message); }
  }

  async function refreshWorkspace(id = workspaceId) {
    if (!id) return;
    try {
      const [r, e] = await Promise.all([
        request<Run[]>(`/v1/runs?workspace_id=${encodeURIComponent(id)}`),
        request<Experiment[]>(`/v1/experiments?workspace_id=${encodeURIComponent(id)}`),
      ]);
      setRuns(r); setExperiments(e);
    } catch (e) { setError((e as Error).message); }
  }

  useEffect(() => { loadBase(); }, []);
  useEffect(() => {
    if (!workspaceId) return;
    refreshWorkspace(workspaceId);
    const socket = eventSocket(workspaceId);
    socket.onmessage = () => refreshWorkspace(workspaceId);
    return () => socket.close();
  }, [workspaceId]);

  async function submitCommand(e: FormEvent) {
    e.preventDefault();
    if (!workspaceId || !command.trim()) return;
    setBusy(true); setError("");
    try {
      await request("/v1/commands", {
        method: "POST",
        body: JSON.stringify({workspace_id: workspaceId, actor_id: "ui-user", text: command, context: {}}),
      });
      setCommand("");
      refreshWorkspace();
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  }

  const active = runs.filter(r => ["QUEUED", "STARTING", "RUNNING", "CANCEL_REQUESTED"].includes(r.status));
  const history = runs.filter(r => !active.includes(r));

  return <div className="shell">
    <aside>
      <div className="brand">AI LAB <small>draft</small></div>
      <nav>
        <button className="nav active">Overview</button>
        <button className="nav">Experiments</button>
        <button className="nav">Runs</button>
        <button className="nav">Data</button>
        <button className="nav">Compute</button>
        <button className="nav">Team</button>
      </nav>
      <div className="compute">
        <div className="section-title">Compute</div>
        {providers.flatMap(p => p.accounts.map(a =>
          <div className="account" key={p.name + a.account_ref}>
            <span className={a.available ? "dot ok" : "dot bad"} />
            <div><b>{a.display_name}</b><small>{p.name}</small></div>
          </div>
        ))}
      </div>
    </aside>

    <main>
      <header>
        <div>
          <div className="eyebrow">WORKSPACE</div>
          <select value={workspaceId} onChange={e => setWorkspaceId(e.target.value)}>
            <option value="">Select workspace</option>
            {workspaces.map(w => <option key={w.id} value={w.id}>{w.name}</option>)}
          </select>
        </div>
        <button className="secondary" onClick={() => {loadBase(); refreshWorkspace();}}>Refresh</button>
      </header>

      <form className="command" onSubmit={submitCommand}>
        <div>
          <span>Ask Agent</span>
          <input
            value={command}
            onChange={e => setCommand(e.target.value)}
            placeholder='e.g. "replace attention with Gated DeltaNet and validate on full fold 0"'
          />
        </div>
        <button disabled={busy || !workspaceId}>{busy ? "Planning…" : "Run idea"}</button>
      </form>

      {error && <div className="error"><b>Action failed</b><span>{error}</span><button onClick={() => setError("")}>×</button></div>}

      {!workspaces.length && <section className="empty">
        <h2>No workspace yet</h2>
        <p>Create one with POST /v1/workspaces. Workspace creation UI is intentionally deferred until auth/team roles are defined.</p>
      </section>}

      <section>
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
    </main>
  </div>;
}
