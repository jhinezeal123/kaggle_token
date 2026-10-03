from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import uuid

import pytest

from agent_platform.apps.bootstrap import Platform, build_report_exporter
from agent_platform.apps.export_report import main
from agent_platform.apps.settings import Settings
from agent_platform.domain.entities import Run
from agent_platform.domain.enums import RunStatus
from agent_platform.infrastructure.persistence.coordinator_lock import CoordinatorLock


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _source(tmp_path: Path):
    data_dir = tmp_path / "coordinator"
    data_dir.mkdir()
    platform = Platform(Settings(catalog_path=data_dir / "catalog.sqlite3"))
    platform.catalog.initialize()
    workspace = platform.workspaces.create(
        name="Synthetic report fixture",
        slug="report-fixture-" + uuid.uuid4().hex[:8],
        actor_id="owner-fixture",
    )
    return platform, data_dir, workspace


def _add_run(platform, workspace, *, name, subtype, notebook_type, metrics, status=RunStatus.SUBMISSION_UNCERTAIN):
    runtime = platform.workspace(workspace.id)
    experiment = runtime.experiments.create(
        workspace_id=workspace.id,
        name=name,
        objective="Exercise a local Markdown report",
        actor_id="owner-fixture",
        change_summary="Synthetic only",
        validation_scope="three-row held-out fixture",
        config={"recipe": "fixture.recipe", "task_subtype": subtype, "credential_env_name": "SHOULD_NOT_EXPORT"},
        tags=["synthetic", "local-fixture"],
        target_metrics=["mse"] if subtype == "Training" else [],
    )
    runtime.experiments.attach_code(experiment.id, code_ref="fixture-source-v1", notebook_path="private/local/path.ipynb", actor_id="owner-fixture")
    data_spec = {
        "dataset_id": "toy-csv", "name": "toy.csv", "version": "v1", "sha256": "a" * 64,
        "split": "held-out-three-rows", "synthetic": True,
        "synthetic_data_policy": "synthetic rows only", "private_path": "C:/Users/private/key.json",
    }
    evaluation = {
        "schema": "synthetic-mse", "version": "1", "metric": "mse", "direction": "minimize",
        "dataset": "toy-csv", "split": "held-out-three-rows", "scope": "three synthetic rows", "seed": 17,
    }
    run = Run(
        workspace_id=workspace.id,
        experiment_id=experiment.id,
        provider="local",
        requested_by="owner-fixture",
        spec_snapshot={"tags": ["synthetic"], "execution_spec": {
            "recipe": "fixture.recipe", "task_subtype": subtype, "notebook_type": notebook_type,
            "source_sha256": "b" * 64, "source_path": "C:/Users/private/source.py",
            "data_spec": data_spec, "evaluation": evaluation if subtype == "Training" else {},
        }},
    )
    run.transition(RunStatus.QUEUED)
    run.transition(status, error="saved ambiguous launch state" if status == RunStatus.SUBMISSION_UNCERTAIN else None)
    for key, value in metrics.items():
        run.record_metric(key, value, primary=(key == "mse"))
    runtime.run_repository.save(run)
    return runtime, experiment, run


def test_export_reads_active_coordinator_and_projects_only_selected_workspace(tmp_path):
    platform, data_dir, workspace = _source(tmp_path)
    runtime, _, training = _add_run(
        platform, workspace, name="Synthetic MSE", subtype="Training", notebook_type="TRAINING",
        metrics={"mse": 0.125},
    )
    etc_runtime, _, etc_run = _add_run(
        platform, workspace, name="CSV processing", subtype="Processing", notebook_type="ETC",
        metrics={"rows_processed": 3},
    )
    report_content = b"local fixture output\n"
    report_path = data_dir / "artifacts" / training.id / "output" / "report.md"
    report_path.parent.mkdir(parents=True)
    report_path.write_bytes(report_content)
    runtime.workbench.add_artifact(training.id, "report", "output/report.md", _sha(report_content), len(report_content))
    runtime.workbench.append_log(training.id, "safe-log-sentinel stays opt-in")
    etc_runtime.workbench.add_artifact(etc_run.id, "report", "output/not-created.md", "c" * 64, 20)

    comment = runtime.collaboration.comment_on_run(
        training.id, author_id="reviewer-fixture", body="Review <script>alert(1)</script> scope and held-out rows."
    )
    request = runtime.workbench.create_request(
        workspace.id, "owner-fixture", "Review the synthetic transformation", "Processing", "codex-local",
        [("resolve_agent", "WAITING_USER", "No live request is authorized")],
        details={
            "baseline_id": "base-fixture", "data_spec": {"dataset_id": "toy-csv", "version": "v1", "sha256": "a" * 64},
            "evaluation": None, "autonomy": "propose_only", "budget": {"max_minutes": 5, "max_repair_attempts": 0},
            "waiting_reason": "G2 selections are incomplete", "required_action": "Pin local fixture inputs before a future request",
            "report": {"summary": "Saved proposal for owner review", "comparability": "UNVERIFIED", "measured_run_id": None,
                "evidence": {"source_validation": "static_syntax_and_ast_only", "source_executed": False, "runtime_verified": False}},
        },
    )
    diff_content = b"FILE transform.py\ndef transform(rows):\n    return rows\n"
    diff_path = data_dir / "research" / request["id"] / "proposed.diff"
    diff_path.parent.mkdir(parents=True)
    diff_path.write_bytes(diff_content)
    runtime.workbench.update_request_progress(
        workspace.id, request["id"], status="WAITING_USER", stage="review", state="WAITING_USER",
        detail="Diff saved", fields={"report": {
            "summary": "Saved proposal for owner review", "comparability": "UNVERIFIED",
            "measured_run_id": None, "code_diff": f"{request['id']}/proposed.diff", "diff_sha256": _sha(diff_content),
            "evidence": {"source_validation": "static_syntax_and_ast_only", "source_executed": False, "runtime_verified": False},
        }},
    )
    other = platform.workspaces.create(
        name="Other workspace", slug="report-other-" + uuid.uuid4().hex[:8], actor_id="other-owner"
    )
    other_runtime = platform.workspace(other.id)
    other_runtime.experiments.create(workspace_id=other.id, name="must stay isolated", objective="isolation", actor_id="other-owner")

    lock = CoordinatorLock(data_dir / "coordinator.lock")
    lock.acquire()
    try:
        with closing(sqlite3.connect(data_dir / "workspaces" / f"{workspace.id}.sqlite3")) as db:
            before = {
                "runs": db.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
                "jobs": db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],
                "events": db.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            }
        destination = tmp_path / "exported-workspace"
        result = build_report_exporter().export(data_dir, workspace.id, destination)
        text = (destination / "report.md").read_text(encoding="utf-8")
        assert result["run_count"] == 2
        assert "Synthetic MSE" in text and "CSV processing" in text
        assert "0.125" in text and r"rows_processed" in text and "3" in text
        assert "synthetic" in text and "held-out-three-rows" in text
        assert "SUBMISSION_UNCERTAIN" in text and "saved ambiguous launch state" in text
        assert "local file hash verified" in text and "proposed diff" in text.lower()
        assert "static syntax and AST structure only; source was not executed or runtime-verified" in text
        assert report_path.resolve().as_uri() in text and diff_path.resolve().as_uri() in text
        assert _sha(diff_content) in text and "safe-log-sentinel" not in text
        assert "other workspace" not in text and "must stay isolated" not in text
        assert "SHOULD_NOT_EXPORT" not in text and "private_path" not in text and "C:/Users/private" not in text
        assert "<script>" not in text and "&lt;script&gt;" in text
        assert comment.id
        assert "unverified: local artifact is missing" in text
        with closing(sqlite3.connect(data_dir / "workspaces" / f"{workspace.id}.sqlite3")) as db:
            after = {
                "runs": db.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
                "jobs": db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],
                "events": db.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            }
        assert after == before
    finally:
        lock.release()


def test_export_reads_a_released_v3_catalog_without_migrating_it(tmp_path):
    platform, data_dir, workspace = _source(tmp_path)
    _add_run(platform, workspace, name="Released schema", subtype="Training",
             notebook_type="TRAINING", metrics={"mse": 0.5})
    catalog_path = data_dir / "catalog.sqlite3"
    with closing(sqlite3.connect(catalog_path)) as catalog:
        tables = {row[0] for row in catalog.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "workspace_account_grants" in tables
        # Reproduce the released catalog shape: the v4 step is purely additive.
        catalog.execute("DROP TABLE workspace_account_grants")
        catalog.execute("PRAGMA user_version=3")
        catalog.commit()
    before = catalog_path.read_bytes()

    destination = tmp_path / "exported-released-schema"
    result = build_report_exporter().export(data_dir, workspace.id, destination)
    text = (destination / "report.md").read_text(encoding="utf-8")
    assert result["run_count"] == 1
    assert "Released schema" in text
    # The export reports and never migrates its read-only source.
    assert catalog_path.read_bytes() == before
    with closing(sqlite3.connect(catalog_path)) as catalog:
        assert catalog.execute("PRAGMA user_version").fetchone()[0] == 3
    with pytest.raises(ValueError, match="unsupported"):
        with closing(sqlite3.connect(catalog_path)) as catalog:
            catalog.execute("PRAGMA user_version=5")
            catalog.commit()
        try:
            build_report_exporter().export(data_dir, workspace.id, tmp_path / "exported-future-schema")
        finally:
            with closing(sqlite3.connect(catalog_path)) as catalog:
                catalog.execute("PRAGMA user_version=3")
                catalog.commit()
    assert (tmp_path / "exported-future-schema").exists() is False


def test_export_redacts_auth_data_and_marks_unsafe_or_mismatched_evidence(tmp_path):
    platform, data_dir, workspace = _source(tmp_path)
    runtime, _, run = _add_run(
        platform, workspace, name="Secret safety", subtype="Training", notebook_type="TRAINING", metrics={"mse": 0.25}
    )
    runtime.workbench.add_artifact(run.id, "source", "../../outside.txt", "d" * 64, 1)
    mismatch_content = b"artifact content differs from its pin"
    mismatch_path = data_dir / "artifacts" / run.id / "output" / "tampered.csv"
    mismatch_path.parent.mkdir(parents=True)
    mismatch_path.write_bytes(mismatch_content)
    runtime.workbench.add_artifact(run.id, "dataset", "output/tampered.csv", "f" * 64, len(mismatch_content))
    runtime.workbench.append_log(run.id, "api_key=credential-sentinel-for-report-test")
    runtime.collaboration.comment_on_run(
        run.id, author_id="reviewer-fixture", body="password=comment-sentinel-for-report-test"
    )
    request = runtime.workbench.create_request(
        workspace.id, "owner-fixture", "Safe report path", "Training", "codex-local",
        [("resolve_agent", "WAITING_USER", "Review needed")],
        details={"report": {"summary": "Saved", "comparability": "UNVERIFIED"}},
    )
    # The generated request path in the payload is intentionally replaced with traversal.
    runtime.workbench.update_request_progress(
        workspace.id, request["id"], status="WAITING_USER", stage="review", state="WAITING_USER",
        detail="Unsafe fixture path", fields={"report": {
            "summary": "Saved", "comparability": "UNVERIFIED", "code_diff": "../../outside.diff", "diff_sha256": "e" * 64,
        }},
    )
    user_id = "owner-fixture"
    with closing(sqlite3.connect(data_dir / "catalog.sqlite3")) as db:
        db.execute("INSERT INTO sessions(token_hash,user_id,csrf_token,expires_at) VALUES(?,?,?,?)",
                   ("session-hash-sentinel", user_id, "csrf-secret-sentinel", "2099-01-01T00:00:00+00:00"))
        db.execute("INSERT INTO oauth_flows(state_hash,verifier,expires_at) VALUES(?,?,?)",
                   ("oauth-state-sentinel", "oauth-verifier-sentinel", "2099-01-01T00:00:00+00:00"))
        db.commit()
        auth_before = db.execute("SELECT token_hash,csrf_token FROM sessions").fetchall(), db.execute("SELECT state_hash,verifier FROM oauth_flows").fetchall()

    destination = tmp_path / "safe-export"
    build_report_exporter().export(data_dir, workspace.id, destination, include_logs=True)
    text = (destination / "report.md").read_text(encoding="utf-8")
    assert "outside.txt" in text and "unverified: artifact path is absolute, external, or traverses directories" in text
    assert "tampered.csv" in text and "unverified: local file SHA-256 does not match the recorded pin" in text
    assert "unverified: proposal path is not the request-owned proposed.diff path" in text
    assert "redacted sensitive content" in text
    assert "credential-sentinel-for-report-test" not in text and "comment-sentinel-for-report-test" not in text
    assert "session-hash-sentinel" not in text and "csrf-secret-sentinel" not in text
    assert "oauth-state-sentinel" not in text and "oauth-verifier-sentinel" not in text
    assert "<details>" in text and r"api_key" not in text
    with closing(sqlite3.connect(data_dir / "catalog.sqlite3")) as db:
        auth_after = db.execute("SELECT token_hash,csrf_token FROM sessions").fetchall(), db.execute("SELECT state_hash,verifier FROM oauth_flows").fetchall()
    assert auth_after == auth_before


def test_export_rejects_invalid_workspace_and_existing_or_nested_destination(tmp_path, capsys):
    platform, data_dir, workspace = _source(tmp_path)
    adapter = build_report_exporter()
    with pytest.raises(ValueError, match="generated ws_ UUID"):
        adapter.export(data_dir, "../../catalog", tmp_path / "invalid-workspace")
    with pytest.raises(ValueError, match="Workspace not found"):
        adapter.export(data_dir, "ws_" + "f" * 32, tmp_path / "unknown-workspace")
    existing = tmp_path / "existing-export"
    existing.mkdir()
    with pytest.raises(FileExistsError, match="must not already exist"):
        adapter.export(data_dir, workspace.id, existing)
    with pytest.raises(ValueError, match="outside the coordinator"):
        adapter.export(data_dir, workspace.id, data_dir / "nested-export")

    cli_destination = tmp_path / "cli-success"
    assert main(["--data-dir", str(data_dir), "--workspace-id", workspace.id,
                 "--destination", str(cli_destination)]) == 0
    cli_result = json.loads(capsys.readouterr().out)
    assert cli_result["ok"] is True and Path(cli_result["report"]).is_file()

    with pytest.raises(SystemExit) as help_exit:
        main(["--help"])
    assert help_exit.value.code == 0 and "--include-logs" in capsys.readouterr().out
    assert main(["--data-dir", str(data_dir / "missing"), "--workspace-id", workspace.id,
                 "--destination", str(tmp_path / "cli-error")]) == 2
    assert '"ok": false' in capsys.readouterr().err.lower()
