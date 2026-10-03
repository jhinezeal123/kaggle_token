"""Read-only measured execution report for one research request.

These tests use the shipped composition: a temporary real SQLite catalog and
workspace database, the real job queue, the real LocalNotebookEnv/supervisor
subprocess and the real bundle/result contracts. The only stand-in anywhere is
the deterministic in-process AgentRuntime that produces the proposal source: it
never launches a real agent CLI and never touches the network.

The measured report must be derived from persisted rows only, so every test here
also checks that the request's own unmeasured proposal report is untouched and
that a read changes no row, job or event.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import replace
from types import SimpleNamespace

from agent_platform.apps.api.auth import SESSION_COOKIE
from agent_platform.apps.bootstrap import Platform
from agent_platform.application.comparison import compare_runs
from agent_platform.domain.entities import Run
from agent_platform.domain.enums import RunStatus
from agent_platform.tests import test_proposal_runs as etc_harness
from agent_platform.tests import test_proposal_training_runs as training_harness


def _get(client, workspace_id, request_id, **params):
    return client.get(f"/v1/workspaces/{workspace_id}/requests/{request_id}/executions", params=params)


def _drain(platform, runtime):
    """Process every queued run.submit job with the real local execution path."""
    while True:
        job = runtime.jobs.dequeue(kind="run.submit", require_execution=True)
        if job is None:
            return
        platform._process_submission(runtime, job)


def _run_snapshot(runtime, workspace_id):
    """Exact persisted run rows plus the job and event ledgers for one workspace."""
    return {
        "runs": [(run.id, run.version, json.dumps(run.spec_snapshot, sort_keys=True), run.status.value,
                  json.dumps(run.metrics, sort_keys=True)) for run in runtime.run_repository.list(workspace_id=workspace_id)],
        "jobs": runtime.jobs.counts_by_state(),
        "events": [(event.sequence, event.event_type, json.dumps(event.payload, sort_keys=True))
                   for event in runtime.events.list(workspace_id)],
    }


def _request_snapshot(runtime, workspace_id, request_id):
    request = runtime.workbench.get_request(workspace_id, request_id)
    return json.dumps(request, sort_keys=True, default=str)


def _db_counts(path):
    """Row count of every table in a real SQLite file (the no-write witness)."""
    with sqlite3.connect(path) as db:
        tables = [row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()]
        return {table: db.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] for table in tables}


def _training_success(platform):
    prepared = training_harness._prepare_training_proposal(platform)
    with training_harness._client(platform) as client:
        response = training_harness._approve(client, prepared.workspace.id, prepared.request_id,
                                             "measured-report-training-1")
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
    run = training_harness._run_queued(platform, prepared.runtime, run_id)
    assert run.status == RunStatus.SUCCEEDED, run.error_message
    return SimpleNamespace(workspace=prepared.workspace, runtime=prepared.runtime,
                           request_id=prepared.request_id, experiment=prepared.experiment,
                           service=prepared.service, agent=prepared.agent, run=run, run_id=run_id)


def _manual_run(runtime, workspace_id, experiment_id, *, spec=None, status=RunStatus.SUCCEEDED,
                metrics=("mse", 0.5), request_key=None):
    """A persisted immutable run row: the honest way to stage a foreign reference."""
    run = Run(workspace_id=workspace_id, experiment_id=experiment_id, provider="local",
              requested_by="local-user", request_key=request_key,
              spec_snapshot=spec if spec is not None else {"execution_spec": {"notebook_type": "TRAINING"}})
    for step in {RunStatus.PENDING: (), RunStatus.QUEUED: (RunStatus.QUEUED,),
                 RunStatus.RUNNING: (RunStatus.QUEUED, RunStatus.STARTING, RunStatus.RUNNING),
                 RunStatus.SUCCEEDED: (RunStatus.QUEUED, RunStatus.STARTING, RunStatus.RUNNING, RunStatus.SUCCEEDED),
                 RunStatus.FAILED: (RunStatus.QUEUED, RunStatus.STARTING, RunStatus.RUNNING, RunStatus.FAILED),
                 RunStatus.CANCELLED: (RunStatus.QUEUED, RunStatus.STARTING, RunStatus.RUNNING, RunStatus.CANCELLED),
                 }[status]:
        run.transition(step)
    if metrics is not None and status == RunStatus.SUCCEEDED:
        run.record_metric(metrics[0], metrics[1], primary=True)
    runtime.run_repository.save(run)
    return run


def test_measured_training_success_reports_exact_persisted_facts_and_keeps_the_proposal_report_unmeasured(platform):
    prepared = _training_success(platform)
    persisted = prepared.runtime.runs.require(prepared.run_id)
    with training_harness._client(platform) as client:
        payload = _get(client, prepared.workspace.id, prepared.request_id).json()

    assert payload["kind"] == "measured_execution_report"
    assert payload["narrative"] is False and payload["source"] == "persisted_workspace_rows_and_collected_evidence"
    assert payload["integrity"] == {"unlinked_mismatched_rows": 0, "writes_performed": False,
                                   "measured_facts_only": True}
    assert payload["workspace_id"] == prepared.workspace.id
    request = payload["request"]
    assert request["id"] == prepared.request_id and request["status"] == "SUCCEEDED"
    assert request["created_by"] == "local-user" and request["baseline_id"] == prepared.experiment.id
    assert request["proposal_report_unchanged"] is True
    assert request["proposal_report"]["evidence"]["source_executed"] is False
    assert request["proposal_report"]["evidence"]["measured_run_id"] is None
    assert request["proposal_report"]["evidence"]["metrics_available"] is False
    assert request["proposal_report"]["comparability"] == "UNVERIFIED"
    assert request["proposal_report"]["measured_run_id"] is None

    assert payload["page"]["returned"] == 1 and payload["page"]["truncated"] is False
    assert [attempt["run_id"] for attempt in payload["attempts"]] == [prepared.run_id]
    attempt = payload["attempts"][0]
    assert attempt["status"] == "SUCCEEDED" and attempt["terminal"] is True
    assert attempt["provider"] == "local" and attempt["launched_by"] == "local-user"
    assert attempt["approved_by"] == "local-user"
    assert attempt["measured"] is True
    assert attempt["metric"]["name"] == "mse"
    assert attempt["metric"]["value"] == persisted.metrics["mse"] == persisted.primary_metric_value
    assert attempt["metric"]["all"] == {"mse": persisted.metrics["mse"]}
    assert attempt["scope"] == {"provider": "local", "notebook_type": "TRAINING", "task_subtype": "Training",
                                "recipe": "training.linear_synthetic", "task_scope": "scored_training",
                                "data": "synthetic", "official_score": False, "evaluation_metric": "mse",
                                "evaluation_direction": "minimize", "score_registered": True}
    assert attempt["provenance"]["request_id"] == prepared.request_id and attempt["provenance"]["frozen"] is True
    assert attempt["provenance"]["diff_sha256"] == request["proposal_report"]["diff_sha256"]
    assert attempt["collected_evidence"]["state"] == "SUCCEEDED"
    assert attempt["collected_evidence"]["handle_recorded"] is True
    assert attempt["collected_evidence"]["artifacts_truncated"] is False
    assert attempt["artifacts"]["required_kinds"] == ["checkpoint", "report"]
    assert attempt["artifacts"]["missing_required_kinds"] == []
    assert {"checkpoint", "report"}.issubset(set(attempt["artifacts"]["present_kinds"]))
    stored = {item["kind"]: item for item in prepared.runtime.workbench.artifacts(prepared.run_id)}
    reported = {item["kind"]: item for item in attempt["artifacts"]["items"]}
    for kind in ("checkpoint", "report"):
        assert reported[kind]["sha256"] == stored[kind]["sha256"]
        assert reported[kind]["size_bytes"] == stored[kind]["size_bytes"]
    assert attempt["reasons"] == []
    # No reference was supplied, so no comparability is claimed anywhere.
    assert attempt["comparison"] == {"state": "no_reference", "reference_run_id": None, "verdict": None,
                                     "reason": "No explicit reference_run_id was supplied; no comparability is claimed."}
    assert payload["comparison"]["state"] == "no_reference" and payload["comparison"]["verdicts"] == []
    assert "no newest attempt is chosen" in payload["comparison"]["reason"]


def test_repeated_reads_are_identical_and_change_no_row_job_event_or_agent_state(platform):
    prepared = _training_success(platform)
    runtime, workspace_id = prepared.runtime, prepared.workspace.id
    workspace_db = platform.catalog.workspace_path(workspace_id)
    catalog_db = platform.catalog.path

    def snapshot():
        return {"runs": _run_snapshot(runtime, workspace_id),
                "request": _request_snapshot(runtime, workspace_id, prepared.request_id),
                "stages": json.dumps(runtime.workbench.get_request(workspace_id, prepared.request_id)["stages"], sort_keys=True),
                "agent_prompts": json.dumps({key: list(value) for key, value in prepared.agent.prompts.items()}, sort_keys=True),
                "workspace_db_rows": _db_counts(workspace_db),
                "catalog_db_rows": _db_counts(catalog_db)}

    before = snapshot()
    counting_is_stable = snapshot() == before
    with training_harness._client(platform) as client:
        first = _get(client, workspace_id, prepared.request_id)
        second = _get(client, workspace_id, prepared.request_id)
        assert first.status_code == 200 and second.status_code == 200
        assert first.content == second.content
        assert _get(client, workspace_id, prepared.request_id, limit=25).content == first.content
        assert _get(client, workspace_id, prepared.request_id, after="").content == first.content
        # A smaller page returns the same attempt rows with an explicit page size.
        one = _get(client, workspace_id, prepared.request_id, limit=1).json()
        assert one["page"]["limit"] == 1 and one["attempts"] == first.json()["attempts"]
    after = snapshot()
    assert before == after
    assert counting_is_stable, "the measurement itself must not write"
    assert before["workspace_db_rows"]["runs"] == 1 and before["workspace_db_rows"]["artifacts"] >= 3
    assert before["workspace_db_rows"]["events"] >= 1
    assert before["catalog_db_rows"]["workspaces"] >= 1
    assert before["runs"]["jobs"] == after["runs"]["jobs"]
    assert before["runs"]["events"] == after["runs"]["events"]
    assert runtime.jobs.counts_by_state().get("pending", 0) == 0
    assert runtime.workbench.execution(prepared.run_id).state == "SUCCEEDED"


def test_processing_attempt_is_outputs_only_with_no_score(platform):
    workspace, runtime, _, request_id = etc_harness._create_proposal(platform)
    with etc_harness._client(platform) as client:
        approved = etc_harness._approve(client, workspace.id, request_id)
        assert approved.status_code == 202, approved.text
        run_id = approved.json()["id"]
        platform._process_submission(runtime, runtime.jobs.dequeue(kind="run.submit", require_execution=True))
    run = runtime.runs.require(run_id)
    assert run.status == RunStatus.SUCCEEDED and run.metrics == {}
    with etc_harness._client(platform) as client:
        payload = _get(client, workspace.id, request_id).json()
    attempt = payload["attempts"][0]
    assert attempt["run_id"] == run_id and attempt["status"] == "SUCCEEDED"
    assert attempt["metric"] is None and attempt["measured"] is False
    assert attempt["scope"]["notebook_type"] == "ETC" and attempt["scope"]["task_scope"] == "outputs_only"
    assert attempt["scope"]["score_registered"] is False and attempt["scope"]["data"] == "pinned_file"
    assert attempt["scope"]["official_score"] is False
    assert "outputs_only_task_has_no_registered_score" in attempt["reasons"]
    assert attempt["artifacts"]["required_kinds"] == ["dataset", "summary", "report"]
    assert attempt["artifacts"]["missing_required_kinds"] == []
    assert payload["request"]["proposal_report"]["evidence"]["source_executed"] is False
    assert payload["request"]["proposal_report"]["measured_run_id"] is None


def test_failed_and_nonterminal_attempts_never_carry_a_successful_score(platform):
    workspace, runtime, _, request_id = etc_harness._create_proposal(
        platform, source=etc_harness._source(omit_summary=True))
    with etc_harness._client(platform) as client:
        approved = etc_harness._approve(client, workspace.id, request_id)
        assert approved.status_code == 202, approved.text
        failed_run_id = approved.json()["id"]
        # A second, still-queued attempt of the same request must stay non-terminal.
        queued = etc_harness._approve(client, workspace.id, request_id, "approve-2")
        assert queued.status_code == 202, queued.text
        queued_run_id = queued.json()["id"]
        platform._process_submission(runtime, runtime.jobs.dequeue(kind="run.submit", require_execution=True))
    assert runtime.runs.require(failed_run_id).status == RunStatus.FAILED
    assert runtime.runs.require(queued_run_id).status == RunStatus.QUEUED
    with etc_harness._client(platform) as client:
        payload = _get(client, workspace.id, request_id).json()
    attempts = {attempt["run_id"]: attempt for attempt in payload["attempts"]}
    assert set(attempts) == {failed_run_id, queued_run_id}
    failed, queued = attempts[failed_run_id], attempts[queued_run_id]
    assert failed["status"] == "FAILED" and failed["metric"] is None and failed["measured"] is False
    assert "failed_no_successful_score" in failed["reasons"]
    assert "summary" in failed["artifacts"]["missing_required_kinds"]
    assert queued["status"] == "QUEUED" and queued["terminal"] is False
    assert queued["metric"] is None and queued["measured"] is False
    assert "not_terminal_no_measured_score" in queued["reasons"]
    assert queued["collected_evidence"]["state"] is None
    assert "no_collected_execution_record" in queued["reasons"]


def test_reference_comparison_reuses_compare_runs_and_refuses_unsuitable_references(platform):
    prepared = training_harness._prepare_training_proposal(platform)
    workspace_id, request_id, runtime = prepared.workspace.id, prepared.request_id, prepared.runtime
    with training_harness._client(platform) as client:
        first = training_harness._approve(client, workspace_id, request_id, "reference-attempt-1")
        second = training_harness._approve(client, workspace_id, request_id, "reference-attempt-2")
        assert first.status_code == 202 and second.status_code == 202
        first_id, second_id = first.json()["id"], second.json()["id"]
        _drain(platform, runtime)
    runs = {run.id: run for run in runtime.run_repository.list(workspace_id=workspace_id)}
    assert runs[first_id].status == RunStatus.SUCCEEDED and runs[second_id].status == RunStatus.SUCCEEDED
    expected = compare_runs(runs[second_id], runs[first_id])
    assert expected["comparable"] is True
    with training_harness._client(platform) as client:
        payload = _get(client, workspace_id, request_id, reference_run_id=first_id).json()
        by_id = {attempt["run_id"]: attempt for attempt in payload["attempts"]}
        assert set(by_id) == {first_id, second_id}
        verdict = by_id[second_id]["comparison"]
        assert verdict["state"] == "verdict" and verdict["reference_run_id"] == first_id
        assert verdict["verdict"] == expected
        assert verdict["verdict"]["comparable"] is True
        assert verdict["verdict"]["left_run_id"] == second_id and verdict["verdict"]["right_run_id"] == first_id
        assert by_id[first_id]["comparison"]["state"] == "self_reference"
        assert payload["comparison"]["state"] == "verdicts"
        assert payload["comparison"]["reference_run_id"] == first_id
        assert [item["run_id"] for item in payload["comparison"]["verdicts"]] == [second_id]

        # A competition-pinned TRAINING reference: a real verdict, explicitly not comparable.
        competition_sha = hashlib.sha256(b"competition csv bytes").hexdigest()
        competition = _manual_run(runtime, workspace_id, prepared.experiment.id, spec={"execution_spec": {
            "notebook_type": "TRAINING", "task_subtype": "Training", "recipe": "training.linear_synthetic",
            "evaluation": dict(training_harness.SYNTHETIC_EVALUATION),
            "data_path": "datasets/competition.csv", "data_path_sha256": competition_sha,
            "data_spec": {"dataset_id": "competition", "sha256": competition_sha, "official_score": True,
                          "notebook_type": "TRAINING"}}}, request_key="competition-reference")
        mixed = _get(client, workspace_id, request_id, reference_run_id=competition.id).json()
        mixed_verdicts = [attempt["comparison"] for attempt in mixed["attempts"]
                          if attempt["comparison"]["state"] == "verdict"]
        assert mixed_verdicts and all(item["verdict"]["comparable"] is False for item in mixed_verdicts)
        assert any("Pinned input bytes or data interpretation differs" in item["verdict"]["reason"]
                   for item in mixed_verdicts)

        # A Processing reference in the same workspace and a non-terminal reference
        # are refused with a reason, never a verdict.
        etc_workspace, etc_runtime, _, etc_request = etc_harness._create_proposal(
            platform, workspace=prepared.workspace, experiment=prepared.experiment)
        assert etc_workspace.id == workspace_id
        etc_approved = etc_harness._approve(client, etc_workspace.id, etc_request, "processing-reference")
        assert etc_approved.status_code == 202, etc_approved.text
        etc_run_id = etc_approved.json()["id"]
        platform._process_submission(etc_runtime, etc_runtime.jobs.dequeue(kind="run.submit", require_execution=True))
        assert etc_runtime.runs.require(etc_run_id).status == RunStatus.SUCCEEDED
        processing = _get(client, workspace_id, request_id, reference_run_id=etc_run_id).json()
        for attempt in processing["attempts"]:
            assert attempt["comparison"]["state"] == "not_comparable"
            assert attempt["comparison"]["verdict"] is None
            assert "needs two TRAINING attempts" in attempt["comparison"]["reason"]
        assert processing["comparison"]["state"] == "no_comparable_attempt"
        pending = _manual_run(runtime, workspace_id, prepared.experiment.id, status=RunStatus.PENDING,
                              metrics=None, request_key="pending-reference")
        nonterminal = _get(client, workspace_id, request_id, reference_run_id=pending.id).json()
        assert all(attempt["comparison"]["state"] == "not_comparable" for attempt in nonterminal["attempts"])
        assert all("need verified success" in attempt["comparison"]["reason"] for attempt in nonterminal["attempts"])


def test_unknown_or_foreign_request_and_reference_are_404_without_foreign_fields(platform):
    prepared = _training_success(platform)
    other = platform.workspaces.create(name="Other workspace", slug="measured-report-other", actor_id="local-user")
    other_runtime = platform.workspace(other.id)
    with training_harness._client(platform) as client:
        unknown_request = _get(client, prepared.workspace.id, "req_" + "f" * 32)
        assert unknown_request.status_code == 404
        unknown_reference = _get(client, prepared.workspace.id, prepared.request_id, reference_run_id="run_" + "f" * 32)
        assert unknown_reference.status_code == 404
        assert prepared.run_id not in unknown_reference.text
        foreign = _get(client, other.id, prepared.request_id)
        assert foreign.status_code == 404 and prepared.run_id not in foreign.text
        # A request of another workspace is not readable through this workspace either.
        assert _get(client, prepared.workspace.id, "req_" + "a" * 32).status_code == 404
    assert other_runtime.run_repository.list(workspace_id=other.id) == []
    assert other_runtime.workbench.list_requests(10) == []


def test_unrelated_or_malformed_runs_are_never_linked_by_experiment_alone(platform):
    prepared = _training_success(platform)
    runtime, workspace_id = prepared.runtime, prepared.workspace.id
    unrelated = _manual_run(runtime, workspace_id, prepared.experiment.id,
                            spec={"execution_spec": {"notebook_type": "TRAINING", "task_subtype": "Training"}},
                            request_key="unrelated-manual-run")
    malformed = _manual_run(runtime, workspace_id, prepared.experiment.id,
                            spec={"execution_spec": {"notebook_type": "TRAINING",
                                                     "research_proposal": "req_" + "a" * 32}},
                            request_key="malformed-provenance-run")
    missing = _manual_run(runtime, workspace_id, prepared.experiment.id,
                          spec={"execution_spec": {"notebook_type": "TRAINING",
                                                   "research_proposal": {"approved_by": "local-user"}}},
                          request_key="no-request-id-run")
    with training_harness._client(platform) as client:
        payload = _get(client, workspace_id, prepared.request_id).json()
    assert [attempt["run_id"] for attempt in payload["attempts"]] == [prepared.run_id]
    assert payload["page"]["returned"] == 1
    listed = {run.id for run in runtime.run_repository.list(workspace_id=workspace_id)}
    assert {unrelated.id, malformed.id, missing.id}.issubset(listed)
    assert payload["integrity"]["unlinked_mismatched_rows"] == 0


def test_multiple_attempts_paginate_and_the_global_run_list_is_not_the_authority(platform):
    prepared = training_harness._prepare_training_proposal(platform)
    workspace_id, request_id, runtime = prepared.workspace.id, prepared.request_id, prepared.runtime
    with training_harness._client(platform) as client:
        approved = [training_harness._approve(client, workspace_id, request_id, f"paging-attempt-{index}")
                    for index in range(3)]
        assert all(response.status_code == 202 for response in approved)
        run_ids = [response.json()["id"] for response in approved]
        _drain(platform, runtime)
        seen, cursor, pages = [], None, 0
        while True:
            params = {"limit": 1}
            if cursor is not None:
                params["after"] = cursor
            payload = _get(client, workspace_id, request_id, **params).json()
            pages += 1
            assert payload["page"]["limit"] == 1
            seen.extend(attempt["run_id"] for attempt in payload["attempts"])
            cursor = payload["page"]["next_after"]
            if cursor is None or pages > 5:
                break
        assert pages == 4 and seen == run_ids
        # More rows in the workspace than the UI's paged list would return: the
        # report still resolves exactly the attempts of this request.
        for index in range(3):
            _manual_run(runtime, workspace_id, prepared.experiment.id, request_key=f"decoy-{index}")
        full = _get(client, workspace_id, request_id).json()
        assert [attempt["run_id"] for attempt in full["attempts"]] == run_ids
        assert full["page"]["returned"] == 3 and full["page"]["truncated"] is False
        # A malformed cursor is refused instead of silently restarting the page.
        bad = _get(client, workspace_id, request_id, after="not-a-cursor")
        assert bad.status_code == 422
        assert "cursor" in bad.json()["detail"]
        assert _get(client, workspace_id, request_id, limit=0).status_code == 422
        assert _get(client, workspace_id, request_id, limit=101).status_code == 422


def test_restarted_platform_rebuilds_the_same_report_from_persisted_rows_only(platform):
    prepared = _training_success(platform)
    workspace_id, request_id = prepared.workspace.id, prepared.request_id
    with training_harness._client(platform) as client:
        before = _get(client, workspace_id, request_id).content
    settings = platform.settings
    platform.close()
    second = Platform(settings)
    try:
        second.initialize()
        runtime = second.workspace(workspace_id)
        assert runtime.run_repository.list(workspace_id=workspace_id)
        with training_harness._client(second) as client:
            after = _get(client, workspace_id, request_id)
            assert after.status_code == 200
            assert after.content == before
            assert after.json()["attempts"][0]["run_id"] == prepared.run_id
            assert after.json()["attempts"][0]["metric"]["value"] == prepared.run.metrics["mse"]
    finally:
        second.close()


def test_bad_cursor_shape_is_refused_before_any_lookup(platform):
    prepared = _training_success(platform)
    with training_harness._client(platform) as client:
        for cursor in ("|", "created-only|", "|run-only", "a|b|c", "with space|run_x"):
            response = _get(client, prepared.workspace.id, prepared.request_id, after=cursor)
            assert response.status_code == 422, cursor


def test_an_uncorroborated_success_claim_never_becomes_a_metric(platform):
    """A persisted success claim without its collected evidence is not a measurement."""
    prepared = _training_success(platform)
    runtime, workspace_id = prepared.runtime, prepared.workspace.id
    probe_spec = {"execution_spec": {
        "notebook_type": "TRAINING", "task_subtype": "Training", "recipe": "training.linear_synthetic",
        "evaluation": dict(training_harness.SYNTHETIC_EVALUATION),
        "result_schema": {"required_artifact_kinds": ["checkpoint", "report"]},
        "research_proposal": {"request_id": prepared.request_id, "approved_by": "local-user",
                              "context_sha256": "c" * 64, "diff_sha256": "d" * 64,
                              "source_sha256": "e" * 64, "data_sha256": None}}}
    bare = _manual_run(runtime, workspace_id, prepared.experiment.id, spec=probe_spec,
                       request_key="bare-claim")
    unverified_record = _manual_run(runtime, workspace_id, prepared.experiment.id, spec=probe_spec,
                                    request_key="claim-with-failed-record")
    runtime.workbench.save_execution(unverified_record.id, "FAILED", "", manifest_sha256="a" * 64, bundle_ref="")
    thin = _manual_run(runtime, workspace_id, prepared.experiment.id, spec=probe_spec,
                       request_key="claim-with-success-record")
    runtime.workbench.save_execution(thin.id, "SUCCEEDED", "", manifest_sha256="b" * 64, bundle_ref="")
    with training_harness._client(platform) as client:
        payload = _get(client, workspace_id, prepared.request_id).json()
    by_id = {attempt["run_id"]: attempt for attempt in payload["attempts"]}
    for run_id in (bare.id, unverified_record.id, thin.id):
        attempt = by_id[run_id]
        assert attempt["status"] == "SUCCEEDED"
        assert attempt["metric"] is None and attempt["measured"] is False
        assert attempt["persisted_metric_claim"] == {"name": "mse", "value": 0.5, "all": {"mse": 0.5}}
        assert "success_claim_uncorroborated_by_collected_evidence" in attempt["reasons"]
    assert "no_collected_execution_record" in by_id[bare.id]["reasons"]
    assert by_id[unverified_record.id]["collected_evidence"]["state"] == "FAILED"
    assert "missing_required_artifact_kinds" in by_id[thin.id]["reasons"]
    assert by_id[thin.id]["artifacts"]["missing_required_kinds"] == ["checkpoint", "report"]
    # The genuine measured attempt of the same request is unaffected.
    genuine = by_id[prepared.run_id]
    assert genuine["measured"] is True and genuine["metric"]["value"] == prepared.run.metrics["mse"]
    assert genuine["reasons"] == [] and genuine["persisted_metric_claim"] == genuine["metric"]


def test_authorized_member_can_read_the_measured_report_and_outsiders_cannot(platform):
    prepared = _training_success(platform)
    workspace_id, request_id = prepared.workspace.id, prepared.request_id
    platform.catalog.ensure_user("github:member", "member")
    platform.catalog.grant(workspace_id, "local-user", "github:member", "member")
    platform.settings = replace(platform.settings, auth_mode="github", github_client_id="fixture",
                                github_client_secret="fixture-secret", github_allowed_logins=("member",),
                                public_url="https://team.example")
    token = platform.catalog.create_session("github:member")
    with training_harness._client(platform, "https://team.example") as client:
        client.cookies.set(SESSION_COOKIE, token, domain="team.example", path="/")
        allowed = _get(client, workspace_id, request_id)
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["attempts"][0]["run_id"] == prepared.run_id
        # Reading grants nothing: the member still cannot approve another attempt.
        denied = training_harness._approve(client, workspace_id, request_id, "member-approval")
        assert denied.status_code == 403
        assert len(prepared.runtime.runs.list(workspace_id=workspace_id)) == 1
    platform.catalog.ensure_user("github:outsider", "outsider")
    outsider_token = platform.catalog.create_session("github:outsider")
    with training_harness._client(platform, "https://team.example") as client:
        client.cookies.set(SESSION_COOKIE, outsider_token, domain="team.example", path="/")
        outsider = _get(client, workspace_id, request_id)
        assert outsider.status_code == 404
        assert prepared.run_id not in outsider.text and "mse" not in outsider.text
