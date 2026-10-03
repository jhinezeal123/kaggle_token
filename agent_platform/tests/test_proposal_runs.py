from __future__ import annotations

from dataclasses import replace
import csv
import hashlib
import json
import os
from pathlib import Path
import subprocess
import textwrap
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from agent_platform.apps.api.auth import SESSION_COOKIE
from agent_platform.apps.api.main import create_app
from agent_platform.infrastructure.persistence.research_proposal_inputs import LocalResearchProposalInputs


CSV_PATH = "agent_platform/data/proposal-fixture.csv"


def _source(*, omit_summary=False):
    summary_artifact = "" if omit_summary else 'artifacts.append({"kind": "summary", "path": "summary.json"})'
    return textwrap.dedent(f'''\
        import csv, json
        from pathlib import Path

        def preflight(context):
            item = context["inputs"]["files"][0]["path"].split("/", 1)[1]
            with (Path(context["input_dir"]) / item).open(encoding="utf-8", newline="") as stream:
                rows = [int(row["value"]) for row in csv.DictReader(stream)]
            return {{"passed": rows == [1, 2, 3], "rows": len(rows)}}

        def run(context):
            item = context["inputs"]["files"][0]["path"].split("/", 1)[1]
            with (Path(context["input_dir"]) / item).open(encoding="utf-8", newline="") as stream:
                values = [int(row["value"]) for row in csv.DictReader(stream)]
            output = Path(context["output_dir"])
            output.mkdir(parents=True, exist_ok=True)
            column = context["config"].get("output_column", "cumulative_processed_value")
            total = 0
            with (output / "processed.csv").open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["value", column])
                for value in values:
                    total += value * 2
                    writer.writerow([value, total])
            (output / "summary.json").write_text(json.dumps({{"rows": len(values), "synthetic": False}}), encoding="utf-8")
            (output / "report.json").write_text(json.dumps({{"task_subtype": "Processing"}}), encoding="utf-8")
            artifacts = [{{"kind": "dataset", "path": "processed.csv"}}]
            {summary_artifact}
            artifacts.append({{"kind": "report", "path": "report.json"}})
            return {{"measurements": {{}}, "payload": {{"rows": len(values), "synthetic": False}}, "artifacts": artifacts}}
    ''').encode("utf-8")


def _create_proposal(platform, *, actor_id="local-user", source=None, task_kind="Processing",
                     official_score=False, outputs=None, workspace=None, experiment=None):
    platform.scheduler.stop()
    if workspace is None:
        workspace = platform.workspaces.create(
            name="Proposal run test", slug=f"proposal-run-{uuid4().hex}", actor_id="local-user",
        )
    runtime = platform.workspace(workspace.id)
    if experiment is None:
        experiment = runtime.experiments.create(
            workspace_id=workspace.id, name="Pinned ETC baseline", objective="Local output contract",
            actor_id="local-user", config={"run_config": {"output_column": "cumulative_processed_value"}},
        )
        experiment = runtime.experiments.attach_code(
            experiment.id, code_ref="baseline:verified", notebook_path="baseline.ipynb", actor_id="local-user",
        )

    csv_bytes = b"value\n1\n2\n3\n"
    dataset_hash = hashlib.sha256(csv_bytes).hexdigest()
    dataset_file = platform.catalog.data_dir / "datasets" / Path(CSV_PATH).name
    dataset_file.parent.mkdir(parents=True, exist_ok=True)
    dataset_file.write_bytes(csv_bytes)
    data_spec = {
        "dataset_id": "sha256:" + dataset_hash, "sha256": dataset_hash,
        "name": Path(CSV_PATH).name, "version": "sha256:" + dataset_hash,
        "notebook_type": "ETC", "official_score": official_score,
        "expected_outputs": outputs or ["output/processed.csv", "output/report.json"],
    }
    runtime.workbench.save_config({
        "baseline": {},
        "data": {"path": CSV_PATH, "version": "sha256:" + dataset_hash, "split": "fixed-three-row"},
        "evaluation": {},
    })
    budget = {"max_minutes": 5, "max_repair_attempts": 0}
    pin = {"baseline_id": experiment.id, "data": data_spec, "evaluation": None,
           "task_kind": "Processing", "mode": "processing_only", "autonomy": "propose_only", "budget": budget}
    context_hash = hashlib.sha256(json.dumps(pin, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    selected_source = source or _source()
    diff = ("FILE workload.py\n" + selected_source.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")).encode("utf-8")
    diff_hash = hashlib.sha256(diff).hexdigest()
    request = runtime.workbench.create_request(
        workspace.id, actor_id, "Create a cumulative output.", task_kind, "codex-local",
        [("validate_request", "SUCCEEDED", "valid"), ("pin_context", "SUCCEEDED", "pinned"),
         ("prepare_code", "SUCCEEDED", "saved"), ("analysis", "SUCCEEDED", "proposed")],
        details={"runtime_kind": "cli", "budget": budget, "autonomy": "propose_only",
                 "baseline_id": experiment.id, "data_spec": data_spec, "evaluation": None,
                 "metrics_allowed": False, "context_sha256": context_hash,
                 "comparability": "UNVERIFIED", "files": ["workload.py"], "diff_sha256": diff_hash},
    )
    request_root = platform.catalog.data_dir / "research" / request["id"]
    (request_root / "source").mkdir(parents=True)
    (request_root / "source" / "workload.py").write_bytes(selected_source)
    (request_root / "proposed.diff").write_bytes(diff)
    report = {
        "evidence": {"code_check": "passed", "source_validation": "static_syntax_and_ast_only",
                     "source_executed": False, "runtime_verified": False,
                     "measured_run_id": None, "metrics_available": False},
        "comparability": "UNVERIFIED", "measured_run_id": None,
        "code_diff": request["id"] + "/proposed.diff", "diff_sha256": diff_hash,
    }
    runtime.workbench.update_request_progress(
        workspace.id, request["id"], status="SUCCEEDED", stage="analysis", state="SUCCEEDED",
        detail="Evidence report saved; no run outcome inferred.",
        fields={"report": report, "comparability": "UNVERIFIED", "files": ["workload.py"],
                "diff_sha256": diff_hash, "diff_path": request["id"] + "/proposed.diff"},
    )
    return workspace, runtime, experiment, request["id"]


def _approve(client, workspace_id, request_id, key="approve-1", extra_headers=None):
    headers={"Idempotency-Key": key, **(extra_headers or {})}
    return client.post(
        f"/v1/workspaces/{workspace_id}/requests/{request_id}/run",
        json={"confirm": True}, headers=headers,
    )


def _client(platform, base_url="http://127.0.0.1"):
    return TestClient(create_app(platform=platform), base_url=base_url, client=("127.0.0.1", 50000))


def test_owner_acceptance_runs_pinned_proposal_through_real_local_queue(platform):
    workspace, runtime, _, request_id = _create_proposal(platform)
    with _client(platform) as client:
        response = _approve(client, workspace.id, request_id)
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
        assert _approve(client, workspace.id, request_id).json()["id"] == run_id
        run = runtime.runs.require(run_id)
        assert run.spec_snapshot["execution_spec"]["task_subtype"] == "Processing"
        assert run.spec_snapshot["execution_spec"]["evaluation"] == {}
        assert run.spec_snapshot["execution_spec"]["result_schema"]["metrics_allowed"] is False

        job = runtime.jobs.dequeue(kind="run.submit", require_execution=True)
        assert job and job.payload["run_id"] == run_id
        platform._process_submission(runtime, job)

    run = runtime.runs.require(run_id)
    assert run.status.value == "SUCCEEDED"
    assert run.metrics == {}
    execution = runtime.workbench.execution(run_id)
    output = Path(execution.bundle_ref) / "output"
    with (output / "processed.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert [(int(row["value"]), int(row["cumulative_processed_value"])) for row in rows] == [(1, 2), (2, 6), (3, 12)]
    result = json.loads((output / "result.json").read_text(encoding="utf-8"))
    assert result["notebook_type"] == "ETC" and result["task_kind"] == "Processing"
    assert result["payload"] == {"rows": 3, "synthetic": False}
    assert result["measurements"] == {}
    assert result["execution_evidence"] == {
        "source_executed": True, "runtime_verified": True, "measured_run_id": run_id,
        "metrics_available": False, "comparability": "UNVERIFIED", "official_score": False,
    }
    assert "Runtime and output contract verified: True" in (output / "report.md").read_text(encoding="utf-8")


def test_owner_approval_rejects_tampered_or_unpinned_proposal_before_enqueue(platform):
    workspace, runtime, _, request_id = _create_proposal(platform)
    source = platform.catalog.data_dir / "research" / request_id / "source" / "workload.py"
    source.write_bytes(_source().replace(b"total += value * 2", b"total += value * 3"))
    with _client(platform) as client:
        changed_source = _approve(client, workspace.id, request_id)
        assert changed_source.status_code == 400
        assert runtime.runs.list(workspace_id=workspace.id) == []
        assert runtime.jobs.counts_by_state().get("pending", 0) == 0

    workspace2, runtime2, _, request2 = _create_proposal(platform, official_score=True)
    with _client(platform) as client:
        bad_score = _approve(client, workspace2.id, request2)
        assert bad_score.status_code == 400
        assert runtime2.runs.list(workspace_id=workspace2.id) == []

    workspace3, runtime3, _, request3 = _create_proposal(platform, outputs=["output/processed.csv"])
    with _client(platform) as client:
        missing_contract = _approve(client, workspace3.id, request3)
        assert missing_contract.status_code == 400
        assert runtime3.runs.list(workspace_id=workspace3.id) == []

    workspace4, runtime4, _, request4 = _create_proposal(platform)
    dataset = platform.catalog.data_dir / "datasets" / Path(CSV_PATH).name
    dataset.write_bytes(b"value\n1\n2\n4\n")
    with _client(platform) as client:
        changed_data = _approve(client, workspace4.id, request4)
        assert changed_data.status_code == 400
        assert runtime4.runs.list(workspace_id=workspace4.id) == []

    workspace5, runtime5, _, request5 = _create_proposal(platform, task_kind="TRAINING")
    with _client(platform, "https://team.example") as client:
        wrong_task = _approve(client, workspace5.id, request5)
        assert wrong_task.status_code == 400
        assert runtime5.runs.list(workspace_id=workspace5.id) == []


def test_proposal_approval_requires_explicit_true_confirmation(platform):
    workspace, runtime, _, request_id = _create_proposal(platform)
    url = f"/v1/workspaces/{workspace.id}/requests/{request_id}/run"
    with _client(platform) as client:
        missing = client.post(url, json={}, headers={"Idempotency-Key": "confirm-missing"})
        rejected = client.post(url, json={"confirm": False}, headers={"Idempotency-Key": "confirm-false"})
    assert missing.status_code == 422
    assert rejected.status_code == 422
    assert runtime.runs.list(workspace_id=workspace.id) == []
    assert runtime.jobs.counts_by_state().get("pending", 0) == 0


def test_proposal_adapter_rejects_same_root_windows_junction(tmp_path):
    if os.name != "nt":
        pytest.skip("Windows junction behavior is platform-specific")
    managed = tmp_path / "managed-research"
    data_root = tmp_path / "managed-data"
    request_root = managed / ("req_" + "a" * 32)
    target = request_root / "source-target"
    junction = request_root / "source"
    target.mkdir(parents=True)
    data_root.mkdir()
    (target / "workload.py").write_bytes(b"def run(context): return {}\n")
    (request_root / "proposed.diff").write_bytes(b"fixture diff\n")
    ps_literal = lambda value: "'" + value.replace("'", "''") + "'"
    create_command = (
        f"New-Item -ItemType Junction -Path {ps_literal(str(junction))} "
        f"-Target {ps_literal(str(target))} -ErrorAction Stop | Out-Null"
    )
    created = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", create_command],
        capture_output=True, text=True, timeout=10,
    )
    if created.returncode != 0:
        pytest.skip(f"Windows host could not create a temporary junction fixture (PowerShell exit {created.returncode})")
    try:
        inputs = LocalResearchProposalInputs(managed, data_root)
        with pytest.raises(ValueError, match="junction|reparse point"):
            inputs.read_proposal(request_root.name)
    finally:
        junction.rmdir()


def test_queue_revalidates_proposal_after_approval_before_local_dispatch(platform):
    workspace, runtime, _, request_id = _create_proposal(platform)
    with _client(platform) as client:
        response = _approve(client, workspace.id, request_id)
        assert response.status_code == 202
    run_id = response.json()["id"]
    source = platform.catalog.data_dir / "research" / request_id / "source" / "workload.py"
    source.write_bytes(_source().replace(b"total += value * 2", b"total += value * 4"))
    launched = []
    runtime.execution.notebook_env.submit = lambda *args, **kwargs: launched.append(args)
    job = runtime.jobs.dequeue(kind="run.submit", require_execution=True)
    assert job and job.payload["run_id"] == run_id
    platform._process_submission(runtime, job)
    assert launched == []
    assert runtime.runs.require(run_id).status.value == "FAILED"
    assert runtime.workbench.execution(run_id) is None


def test_idempotency_key_replay_is_stable_and_conflicting_proposal_is_rejected(platform):
    workspace, runtime, experiment, request_id = _create_proposal(platform)
    _, _, _, other_request = _create_proposal(
        platform, source=_source().replace(b"value * 2", b"value * 3"), workspace=workspace, experiment=experiment,
    )
    with _client(platform) as client:
        first = _approve(client, workspace.id, request_id, "one-key")
        replay = _approve(client, workspace.id, request_id, "one-key")
        conflict = _approve(client, workspace.id, other_request, "one-key")
    assert first.status_code == 202 and replay.json()["id"] == first.json()["id"]
    assert conflict.status_code == 409
    assert len(runtime.runs.list(workspace_id=workspace.id)) == 1


def test_workspace_non_owner_cannot_approve_proposal(platform):
    workspace, _, _, request_id = _create_proposal(platform)
    platform.catalog.ensure_user("github:member", "member")
    platform.catalog.grant(workspace.id, "local-user", "github:member", "member")
    platform.settings = replace(platform.settings, auth_mode="github", github_client_id="fixture",
                                github_client_secret="fixture-secret", github_allowed_logins=("member",),
                                public_url="https://team.example")
    token = platform.catalog.create_session("github:member")
    with _client(platform, "https://team.example") as client:
        client.cookies.set(SESSION_COOKIE, token, domain="team.example", path="/")
        csrf = {"X-AI-Lab-CSRF": client.get("/v1/me").json()["csrf_token"]}
        denied = _approve(client, workspace.id, request_id, "member-key", csrf)
        assert denied.status_code == 403
        assert not any(event.event_type == "run.queued" for event in platform.workspace(workspace.id).events.list(workspace.id))


def test_runner_rejects_processing_result_missing_a_required_artifact(platform):
    workspace, runtime, _, request_id = _create_proposal(platform, source=_source(omit_summary=True))
    with _client(platform) as client:
        response = _approve(client, workspace.id, request_id)
        assert response.status_code == 202
    run_id = response.json()["id"]
    job = runtime.jobs.dequeue(kind="run.submit", require_execution=True)
    assert job and job.payload["run_id"] == run_id
    platform._process_submission(runtime, job)
    assert runtime.runs.require(run_id).status.value == "FAILED"
    assert runtime.runs.require(run_id).metrics == {}


def test_scoped_cli_accept_proposal_sends_owner_confirmation_and_idempotency(monkeypatch, capsys):
    from agent_platform.apps.cli import __main__ as cli

    calls = []
    class Client:
        def __init__(self, *args, **kwargs): pass
        @staticmethod
        def scope(workspace_id): return "/v1/workspaces/" + workspace_id
        def call(self, method, path, body=None, *, headers=None):
            calls.append((method, path, body, headers))
            return {"id": "run_fixture", "status": "QUEUED"}

    monkeypatch.setattr(cli, "ApiClient", Client)
    repo = Path(__file__).resolve().parents[2]
    code = cli.main(["--project", str(repo), "--workspace", "ws_fixture", "run", "accept-proposal",
                     "req_" + "a" * 32, "--idempotency-key", "cli-approval-1", "--json"])
    assert code == 0
    assert calls == [("POST", "/v1/workspaces/ws_fixture/requests/req_" + "a" * 32 + "/run",
                      {"confirm": True}, {"Idempotency-Key": "cli-approval-1"})]
    assert json.loads(capsys.readouterr().out)["id"] == "run_fixture"
