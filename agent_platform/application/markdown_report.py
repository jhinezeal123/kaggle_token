"""Render a safe, read-only workspace history projection as Markdown."""
from __future__ import annotations

import math
import html
from pathlib import Path
from typing import Any

from agent_platform.application.research_service import _has_sensitive_field
from agent_platform.ports.markdown_export import MarkdownExportStore


def _clean(value, limit: int) -> str:
    if value is None:
        return "unknown"
    text = str(value)
    if _has_sensitive_field(text):
        return "[redacted sensitive content]"
    text = text[:limit].replace("\r\n", "\n").replace("\r", "\n").replace("\n", " / ").replace("`", "ˋ")
    return html.escape(text, quote=False) or "(empty)"


def _text(value, *, limit: int = 4000) -> str:
    text = _clean(value, limit)
    for character in "\\*_{}[]()#+!|":
        text = text.replace(character, "\\" + character)
    return text


def _code(value, *, limit: int = 4000) -> str:
    return _clean(value, limit)


def _list(values, *, limit: int = 50) -> str:
    if not isinstance(values, list) or not values:
        return "none recorded"
    return ", ".join(_text(value, limit=500) for value in values[:limit])


def _mapping(mapping) -> list[tuple[str, object]]:
    return sorted(mapping.items()) if isinstance(mapping, dict) else []


def _json_lines(mapping) -> list[str]:
    rows = []
    for key, value in _mapping(mapping):
        if isinstance(value, (str, int, float, bool)) or value is None:
            rows.append(f"- {_text(key, limit=100)}: {_text(value, limit=1000)}")
        elif isinstance(value, list):
            rows.append(f"- {_text(key, limit=100)}: {_list(value)}")
    return rows or ["- None recorded."]


def _metric_lines(metrics) -> list[str]:
    if not isinstance(metrics, dict):
        return ["- No measured metrics or observations recorded."]
    rows = []
    for name, value in sorted(metrics.items()):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            continue
        rows.append(f"- `{_code(name, limit=120)}`: `{value:.12g}`")
    return rows or ["- No measured metrics or observations recorded."]


def render_workspace_report(snapshot: dict, *, include_logs: bool = False) -> str:
    """Render only fields projected and validated by the persistence adapter."""
    workspace = snapshot["workspace"]
    lines = [
        f"# Workspace report: {_text(workspace.get('name'))}",
        "",
        f"- Workspace ID: `{_code(workspace.get('id'), limit=160)}`",
        f"- Slug: `{_code(workspace.get('slug'), limit=160)}`",
        f"- Exported at (UTC): `{_code(snapshot.get('exported_at'), limit=80)}`",
        "- Snapshot scope: catalog and workspace were read in separate SQLite read transactions; changes between those reads may not be represented together.",
        "- Evidence links point to local files on the coordinator and are not copied into this export.",
        "",
        "## Experiments",
        "",
    ]
    experiments = snapshot.get("experiments", [])
    if not experiments:
        lines.append("No experiments recorded.")
    for item in experiments:
        lines.extend([
            f"### {_text(item.get('name'))} (`{_code(item.get('id'), limit=160)}`)",
            "",
            f"- Status: `{_code(item.get('status'), limit=80)}`",
            f"- Created by: {_text(item.get('created_by'), limit=200)}",
            f"- Objective: {_text(item.get('objective'))}",
            f"- Change summary: {_text(item.get('change_summary'))}",
            f"- Code reference: {_text(item.get('code_ref'), limit=500)}",
            f"- Dataset version: {_text(item.get('dataset_version'), limit=300)}",
            f"- Validation scope: {_text(item.get('validation_scope'), limit=500)}",
            f"- Tags: {_list(item.get('tags'))}",
            f"- Target metrics: {_list(item.get('target_metrics'))}",
            f"- Recipe / task subtype: {_text(item.get('recipe'), limit=300)} / {_text(item.get('task_subtype'), limit=100)}",
            f"- Notes: {_text(item.get('notes'))}",
            "",
        ])

    lines.extend(["## Runs", ""])
    runs = snapshot.get("runs", [])
    if not runs:
        lines.append("No runs recorded.")
    for run in runs:
        task_type = run.get("task_subtype") or run.get("notebook_type") or "unknown"
        lines.extend([
            f"### Run `{_code(run.get('id'), limit=160)}`",
            "",
            f"- Experiment: `{_code(run.get('experiment_id'), limit=160)}`",
            f"- Type / provider / status: {_text(task_type, limit=100)} / {_text(run.get('provider'), limit=100)} / `{_code(run.get('status'), limit=80)}`",
            f"- Requested by: {_text(run.get('requested_by'), limit=200)}",
            f"- Created / started / finished: `{_code(run.get('created_at'), limit=80)}` / `{_code(run.get('started_at'), limit=80)}` / `{_code(run.get('finished_at'), limit=80)}`",
            f"- Scope tags: {_list(run.get('scope_tags'))}",
            f"- Code SHA-256: `{_code(run.get('source_sha256'), limit=100)}`",
            "- Data pins:",
        ])
        lines.extend(_json_lines(run.get("data_pins")))
        lines.append("- Evaluation pins:")
        lines.extend(_json_lines(run.get("evaluation_pins")))
        lines.extend([
            "- Recorded metrics / observations:",
            *_metric_lines(run.get("metrics")),
            f"- Progress / ETA: {_text(run.get('progress'), limit=50)} / {_text(run.get('eta_seconds'), limit=50)} seconds",
            f"- Notes: {_text(run.get('notes'))}",
            f"- Error / recovery state: {_text(run.get('error_message'))} / `{_code(run.get('execution_state'), limit=100)}`",
            "- Artifacts (local-only evidence):",
        ])
        artifacts = run.get("artifacts", [])
        if not artifacts:
            lines.append("  - No artifact records.")
        for artifact in artifacts:
            state = _text(artifact.get("verification"), limit=200)
            link = artifact.get("local_link")
            label = f"{_text(artifact.get('kind'), limit=100)} `{_code(artifact.get('relative_path'), limit=300)}` SHA-256 `{_code(artifact.get('sha256'), limit=100)}`"
            if link:
                lines.append(f"  - [{label}](<{link}>) — {state}")
            else:
                lines.append(f"  - {label} — {state}")
        lines.append("")

    lines.extend(["## Research requests", ""])
    requests = snapshot.get("requests", [])
    if not requests:
        lines.append("No research requests recorded.")
    for request in requests:
        budget = request.get("budget")
        if isinstance(budget, dict) and budget:
            budget_text = f"{budget.get('max_minutes', 'unspecified')} minutes; {budget.get('max_repair_attempts', 'unspecified')} repairs"
        else:
            budget_text = "unspecified"
        lines.extend([
            f"### {_text(request.get('task_kind'), limit=100)} request `{_code(request.get('id'), limit=160)}`",
            "",
            f"- Status / profile: `{_code(request.get('status'), limit=80)}` / {_text(request.get('agent_profile'), limit=160)}",
            f"- Created by: {_text(request.get('created_by'), limit=200)}",
            f"- Created / updated: `{_code(request.get('created_at'), limit=80)}` / `{_code(request.get('updated_at'), limit=80)}`",
            f"- Request: {_text(request.get('text'))}",
            f"- Budget / autonomy: {_text(budget_text, limit=200)} / {_text(request.get('autonomy'), limit=100)}",
            f"- Baseline: `{_code(request.get('baseline_id'), limit=160)}`",
            "- Data pins:",
        ])
        lines.extend(_json_lines(request.get("data_pins")))
        lines.append("- Evaluation pins:")
        lines.extend(_json_lines(request.get("evaluation_pins")))
        lines.extend([
            f"- Waiting reason / required action: {_text(request.get('waiting_reason'))} / {_text(request.get('required_action'))}",
            "- Stages:",
        ])
        stages = request.get("stages", [])
        if stages:
            for stage in stages:
                lines.append(f"  - `{_code(stage.get('stage'), limit=100)}`: `{_code(stage.get('state'), limit=80)}` — {_text(stage.get('detail'), limit=1000)} (`{_code(stage.get('updated_at'), limit=80)}`)")
        else:
            lines.append("  - None recorded.")
        report = request.get("report")
        if report:
            lines.append(f"- Analysis: {_text(report.get('summary'))}")
            lines.append(f"- Comparability: `{_code(report.get('comparability'), limit=100)}`; measured run: `{_code(report.get('measured_run_id'), limit=160)}`")
            evidence = report.get("evidence")
            if (isinstance(evidence, dict)
                    and evidence.get("source_validation") == "static_syntax_and_ast_only"
                    and evidence.get("source_executed") is False
                    and evidence.get("runtime_verified") is False):
                lines.append("- Proposed source validation: static syntax and AST structure only; source was not executed or runtime-verified.")
            recommendations = report.get("recommendations", [])
            if recommendations:
                lines.append("- Recommendations:")
                lines.extend(f"  - {_text(value, limit=1000)}" for value in recommendations[:50])
            diff = request.get("diff_artifact")
            if diff:
                label = f"Proposed diff SHA-256 `{_code(diff.get('sha256'), limit=100)}`"
                if diff.get("local_link"):
                    lines.append(f"- [{label}](<{diff['local_link']}>) — {_text(diff.get('verification'), limit=200)}")
                else:
                    lines.append(f"- {label} — {_text(diff.get('verification'), limit=200)}")
        lines.append("")

    lines.extend(["## Notes and comments", ""])
    comments = snapshot.get("comments", [])
    if comments:
        for comment in comments:
            lines.append(f"- `{_code(comment.get('created_at'), limit=80)}` — {_text(comment.get('author_id'), limit=200)} on run `{_code(comment.get('run_id'), limit=160)}`: {_text(comment.get('body'))}")
    else:
        lines.append("No comments recorded.")
    lines.extend(["", "## History", ""])
    events = snapshot.get("events", [])
    if events:
        for event in events:
            lines.append(f"- `{_code(event.get('created_at'), limit=80)}` `{_code(event.get('event_type'), limit=120)}` — {_text(event.get('aggregate_type'), limit=80)} `{_code(event.get('aggregate_id'), limit=160)}`, actor {_text(event.get('actor_id'), limit=200)}")
    else:
        lines.append("No history events recorded.")

    if include_logs:
        lines.extend(["", "## Logs (opt-in; last 200 entries per run)", ""])
        for run in runs:
            if not run.get("logs"):
                continue
            lines.extend([f"<details><summary>Run {_text(run.get('id'), limit=160)} log entries</summary>", ""])
            for item in run["logs"]:
                lines.append(f"- `{_code(item.get('created_at'), limit=80)}` `{_code(item.get('level'), limit=40)}` {_text(item.get('text'), limit=4000)}")
            lines.extend(["", "</details>"])

    return "\n".join(lines).rstrip() + "\n"


class MarkdownReportExporter:
    """Application orchestration for the read-only store and pure renderer."""

    def __init__(self, store: MarkdownExportStore):
        self._store = store

    def export(self, data_dir: Path, workspace_id: str, destination: Path, *, include_logs: bool = False) -> dict[str, Any]:
        projection = self._store.read_workspace(data_dir, workspace_id, include_logs=include_logs)
        content = render_workspace_report(projection, include_logs=include_logs)
        result = self._store.write_report(data_dir, destination, content)
        return {
            **result,
            "workspace_id": workspace_id,
            "experiment_count": len(projection["experiments"]),
            "run_count": len(projection["runs"]),
            "request_count": len(projection["requests"]),
            "include_logs": bool(include_logs),
        }
