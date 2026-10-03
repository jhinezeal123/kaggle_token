"""Read-only measured execution report for one research request.

These tests use the shipped composition: a temporary real SQLite catalog and
workspace database, the real job queue, the real LocalNotebookEnv/supervisor
subprocess and the real bundle/result contracts. The only stand-in anywhere is
the deterministic in-process AgentRuntime that produces the proposal source: it
never launches a real agent CLI and never touches the network.

Everything that is not produced by a real owner-approved local CPU attempt is
written through the persisted repository surface and labelled a
*persisted-contract fixture*: it stages exactly the rows a collection would have
written so that malformed, forged, uncorroborated and comparison-eligibility
cases can be exercised without ever presenting a fixture as a real agent, a real
competition run or a real measurement.

The measured report must be derived from persisted rows only, so every test here
also checks that the request's own unmeasured proposal report is untouched and
that a read changes no row, job or event.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_platform.apps.api.auth import SESSION_COOKIE
from agent_platform.apps.bootstrap import Platform
from agent_platform.application.comparison import compare_runs
from agent_platform.application.research_execution_reports import ResearchExecutionReports
from agent_platform.domain.entities import Run
from agent_platform.domain.enums import RunStatus
from agent_platform.infrastructure.memory import InMemoryRunRepository
from agent_platform.ports.errors import NotFoundError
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


def _execution_spec_of(runtime, run_id):
    """The frozen, immutable execution spec of one persisted attempt."""
    return deepcopy(runtime.runs.require(run_id).spec_snapshot["execution_spec"])


def _manual_run(runtime, workspace_id, experiment_id, *, spec=None, status=RunStatus.SUCCEEDED,
                metrics=("mse", 0.5), request_key=None, created_at=None, metric_row=None):
    """A persisted immutable run row: the honest way to stage a foreign reference.

    ``metric_row`` optionally replaces the persisted metric fields with an explicit
    ``(primary_metric_name, primary_metric_value, metrics_map)`` triple, which is how
    a bad metric row is staged.
    """
    run = Run(workspace_id=workspace_id, experiment_id=experiment_id, provider="local",
              requested_by="local-user", request_key=request_key,
              spec_snapshot=spec if spec is not None else {"execution_spec": {"notebook_type": "TRAINING"}})
    if created_at is not None:
        run.created_at = created_at
    for step in {RunStatus.PENDING: (), RunStatus.QUEUED: (RunStatus.QUEUED,),
                 RunStatus.RUNNING: (RunStatus.QUEUED, RunStatus.STARTING, RunStatus.RUNNING),
                 RunStatus.SUCCEEDED: (RunStatus.QUEUED, RunStatus.STARTING, RunStatus.RUNNING, RunStatus.SUCCEEDED),
                 RunStatus.FAILED: (RunStatus.QUEUED, RunStatus.STARTING, RunStatus.RUNNING, RunStatus.FAILED),
                 RunStatus.CANCELLED: (RunStatus.QUEUED, RunStatus.STARTING, RunStatus.RUNNING, RunStatus.CANCELLED),
                 }[status]:
        run.transition(step)
    if metrics is not None and status == RunStatus.SUCCEEDED:
        run.record_metric(metrics[0], metrics[1], primary=True)
    if metric_row is not None:
        run.primary_metric_name, run.primary_metric_value, run.metrics = metric_row[0], metric_row[1], dict(metric_row[2])
    runtime.run_repository.save(run)
    return run


def _contract_row(runtime, workspace_id, experiment_id, spec, *, request_key, metrics=("mse", 0.5),
                  receipt=("SUCCEEDED", "fixture-handle", "a" * 64, "fixtures/bundle"),
                  artifacts=(("checkpoint", "b" * 64, 128), ("report", "c" * 64, 256)),
                  error_message=None, created_at=None, metric_row=None):
    """A labelled persisted-contract fixture.

    It stages a persisted run row plus exactly the ``run_execution`` and
    ``artifacts`` rows a local collection would have written for it. It is used
    only for malformed, forged, uncorroborated and comparison-eligibility cases -
    never as evidence that a real agent, a real provider or a real competition run
    executed here. ``receipt`` is ``(state, handle, manifest_sha256, bundle_ref)``.
    """
    run = _manual_run(runtime, workspace_id, experiment_id, spec={"execution_spec": deepcopy(spec)},
                      request_key=request_key, metrics=metrics, created_at=created_at, metric_row=metric_row)
    if receipt is not None:
        state, handle, manifest_sha256, bundle_ref = receipt
        runtime.workbench.save_execution(run.id, state, handle,
                                         manifest_sha256=manifest_sha256, bundle_ref=bundle_ref)
    for kind, sha256, size in artifacts:
        runtime.workbench.add_artifact(run.id, kind, f"output/{kind}-{request_key}.json", sha256, size)
    if error_message is not None:
        stored = runtime.runs.require(run.id)
        stored.error_message = error_message
        runtime.run_repository.save(stored)
    return run


def _pinned_run(runtime, workspace_id, experiment_id, request_id, *, run_id, created_at):
    """One persisted run row that pins a request id, with an explicit timestamp."""
    run = Run(workspace_id=workspace_id, experiment_id=experiment_id, provider="local",
              requested_by="local-user", id=run_id,
              spec_snapshot={"execution_spec": {"research_proposal": {"request_id": request_id}}})
    run.created_at = created_at
    runtime.run_repository.save(run)
    return run


def _filler_source(fillers: int) -> str:
    """The real synthetic training recipe, extended to emit ``fillers`` extra
    collected artifacts *before* its required checkpoint and report."""
    artifacts = [{"kind": "filler", "path": f"filler-{index:03d}.json"} for index in range(fillers)]
    artifacts += [{"kind": "checkpoint", "path": "checkpoint.json"},
                  {"kind": "report", "path": "report.json"}]
    source = training_harness._training_source(artifacts=json.dumps(artifacts))
    marker = "    pass\n    mse = (weight - target) ** 2"
    assert marker in source
    loop = ("    for _index in range(" + str(fillers) + "):\n"
            "        (output / ('filler-' + str(_index).zfill(3) + '.json')).write_text('{}', encoding='utf-8')\n")
    return source.replace(marker, loop + "    mse = (weight - target) ** 2")


def _restamp_decoys(workspace_db, run_id: str, *, decoy_kind: str, stamp: str) -> None:
    """Fixture arrangement of *collection timestamps only*.

    A real local run collected every row involved, but the store stamps rows with
    the platform clock (Windows granularity is coarser than the collection loop),
    so the stable ``(created_at, id)`` inventory order is otherwise decided by
    random row ids. Re-stamping the decoy rows older makes the paging scenario
    deterministic; kinds, digests, sizes and paths stay exactly as collected.
    """
    with sqlite3.connect(workspace_db) as db:
        db.execute("UPDATE artifacts SET created_at=? WHERE run_id=? AND kind=?", (stamp, run_id, decoy_kind))
        db.commit()


def _real_filler_attempt(platform, fillers: int, key: str):
    """One genuine owner-approved local CPU success whose collected bundle holds
    ``fillers`` decoy artifacts before its required checkpoint and report."""
    prepared = training_harness._prepare_training_proposal(platform, source=_filler_source(fillers))
    with training_harness._client(platform) as client:
        approved = training_harness._approve(client, prepared.workspace.id, prepared.request_id, key)
        assert approved.status_code == 202, approved.text
        run_id = approved.json()["id"]
    run = training_harness._run_queued(platform, prepared.runtime, run_id)
    assert run.status == RunStatus.SUCCEEDED, run.error_message
    return prepared, run, run_id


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
    assert attempt["artifacts"]["inventory_complete"] is True
    assert attempt["artifacts"]["inventory_limit"] == 500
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
    assert attempt["artifacts"]["inventory_complete"] is True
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

        # A competition-pinned TRAINING reference carrying its full persisted
        # contract (a labelled persisted-contract fixture, never a claim that a real
        # competition run happened here): a real verdict, explicitly not comparable.
        competition_sha = hashlib.sha256(b"competition csv bytes").hexdigest()
        competition = _contract_row(runtime, workspace_id, prepared.experiment.id, {
            "notebook_type": "TRAINING", "task_subtype": "Training", "recipe": "training.linear_synthetic",
            "evaluation": dict(training_harness.SYNTHETIC_EVALUATION),
            "data_path": "datasets/competition.csv", "data_path_sha256": competition_sha,
            "data_spec": {"dataset_id": "competition", "sha256": competition_sha, "official_score": True,
                          "notebook_type": "TRAINING"},
            "result_schema": {"kind": "registered-training-metric", "metric": "mse", "version": "1",
                              "direction": "minimize", "required_artifact_kinds": ["checkpoint", "report"]},
        }, request_key="competition-reference")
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
        # Equal timestamps are tie-broken by run id, so the expected page order is
        # the persisted (created_at, id) order of the three attempts.
        persisted = {run.id: run for run in runtime.run_repository.list(workspace_id=workspace_id)}
        expected_order = [run.id for run in sorted((persisted[run_id] for run_id in run_ids),
                                                   key=lambda item: (item.created_at.isoformat(), item.id))]
        assert pages == 4 and seen == expected_order
        # More rows in the workspace than the UI's paged list would return: the
        # report still resolves exactly the attempts of this request.
        for index in range(3):
            _manual_run(runtime, workspace_id, prepared.experiment.id, request_key=f"decoy-{index}")
        full = _get(client, workspace_id, request_id).json()
        assert sorted(attempt["run_id"] for attempt in full["attempts"]) == sorted(run_ids)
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
    genuine = _execution_spec_of(runtime, prepared.run_id)
    bare = _contract_row(runtime, workspace_id, prepared.experiment.id, genuine,
                         request_key="bare-claim", receipt=None, artifacts=())
    failed_record = _contract_row(runtime, workspace_id, prepared.experiment.id, genuine,
                                  request_key="claim-with-failed-record",
                                  receipt=("FAILED", "fixture-handle", "a" * 64, "fixtures/bundle"))
    thin = _contract_row(runtime, workspace_id, prepared.experiment.id, genuine,
                         request_key="claim-with-success-record",
                         receipt=("SUCCEEDED", "", "b" * 64, ""), artifacts=())
    with training_harness._client(platform) as client:
        payload = _get(client, workspace_id, prepared.request_id).json()
    by_id = {attempt["run_id"]: attempt for attempt in payload["attempts"]}
    for run_id in (bare.id, failed_record.id, thin.id):
        attempt = by_id[run_id]
        assert attempt["status"] == "SUCCEEDED"
        assert attempt["metric"] is None and attempt["measured"] is False
        assert attempt["persisted_metric_claim"] == {"name": "mse", "value": 0.5, "all": {"mse": 0.5}}
        assert "success_claim_uncorroborated_by_collected_evidence" in attempt["reasons"]
    assert "no_collected_execution_record" in by_id[bare.id]["reasons"]
    assert by_id[failed_record.id]["collected_evidence"]["state"] == "FAILED"
    assert "missing_required_artifact_kinds" in by_id[thin.id]["reasons"]
    assert by_id[thin.id]["artifacts"]["missing_required_kinds"] == ["checkpoint", "report"]
    # The genuine measured attempt of the same request is unaffected.
    genuine_attempt = by_id[prepared.run_id]
    assert genuine_attempt["measured"] is True and genuine_attempt["metric"]["value"] == prepared.run.metrics["mse"]
    assert genuine_attempt["reasons"] == [] and genuine_attempt["persisted_metric_claim"] == genuine_attempt["metric"]


def test_rows_with_the_request_id_but_altered_or_missing_pins_are_never_attempts(platform):
    """A row is an attempt only while its frozen pins still match the saved request."""
    prepared = _training_success(platform)
    runtime, workspace_id = prepared.runtime, prepared.workspace.id
    genuine = _execution_spec_of(runtime, prepared.run_id)
    decoy_experiment = runtime.experiments.create(
        workspace_id=workspace_id, name="Decoy baseline", objective="Not the pinned baseline",
        actor_id="local-user", config={"recipe": "training.linear_synthetic", "run_config": {}})

    def variant(change):
        spec = deepcopy(genuine)
        change(spec)
        return spec

    forged = {
        "approver": variant(lambda spec: spec["research_proposal"].update(approved_by="github:intruder")),
        "workspace": variant(lambda spec: spec.update(workspace_id="ws_" + "f" * 32)),
        "spec_baseline": variant(lambda spec: spec.update(experiment_id=decoy_experiment.id)),
        "context": variant(lambda spec: spec["research_proposal"].update(context_sha256="f" * 64)),
        "diff": variant(lambda spec: spec["research_proposal"].update(diff_sha256="f" * 64)),
        "source": variant(lambda spec: spec["research_proposal"].update(source_sha256="f" * 64)),
        "data": variant(lambda spec: spec["research_proposal"].update(data_sha256="f" * 64)),
        "data_spec": variant(lambda spec: spec.update(data_spec={"name": "another dataset"})),
    }
    rows = {name: _contract_row(runtime, workspace_id, prepared.experiment.id, spec, request_key=f"pin-{name}")
            for name, spec in forged.items()}
    # A row whose own persisted baseline is not the pinned baseline of the request.
    foreign_baseline = _contract_row(runtime, workspace_id, decoy_experiment.id, genuine,
                                     request_key="pin-run-baseline")
    # A row with no frozen request pin at all is never even returned by the lookup.
    no_pin = _contract_row(runtime, workspace_id, prepared.experiment.id,
                           {**deepcopy(genuine), "research_proposal": {}}, request_key="pin-missing")
    with training_harness._client(platform) as client:
        payload = _get(client, workspace_id, prepared.request_id)
        assert payload.status_code == 200
        report = payload.json()
    assert [attempt["run_id"] for attempt in report["attempts"]] == [prepared.run_id]
    assert report["integrity"]["unlinked_mismatched_rows"] == len(forged) + 1
    body = payload.text
    for name, run in {**rows, "run_baseline": foreign_baseline, "no_pin": no_pin}.items():
        assert run.id not in body, name
    assert "github:intruder" not in body and "another dataset" not in body
    assert prepared.run_id in body


def test_mismatched_rows_never_block_paging_and_a_foreign_cursor_is_never_used(platform):
    """Mismatched rows are skipped, counted and never become a foreign cursor."""
    prepared = _training_success(platform)
    runtime, workspace_id = prepared.runtime, prepared.workspace.id
    genuine = _execution_spec_of(runtime, prepared.run_id)
    # Mismatched rows are older than the genuine attempt, so the first page of the
    # stable (created_at, id) ordering holds only mismatched rows.
    older = prepared.run.created_at - timedelta(hours=1)
    forged = deepcopy(genuine)
    forged["research_proposal"]["context_sha256"] = "f" * 64
    rows = [_contract_row(runtime, workspace_id, prepared.experiment.id, forged, request_key=f"page-{index}",
                          created_at=older)
            for index in range(3)]
    with training_harness._client(platform) as client:
        first = _get(client, workspace_id, prepared.request_id, limit=2).json()
        assert first["page"]["truncated"] is True
        assert first["page"]["returned"] == 0
        assert first["integrity"]["unlinked_mismatched_rows"] == 2
        cursor = first["page"]["next_after"]
        assert cursor is not None
        second = _get(client, workspace_id, prepared.request_id, limit=2, after=cursor).json()
        # Equal timestamps are tie-broken by run id, so the page order is the sorted one.
        assert cursor.split("|", 1)[1] == sorted(run.id for run in rows)[1]
        assert [attempt["run_id"] for attempt in second["attempts"]] == [prepared.run_id]
        assert second["integrity"]["unlinked_mismatched_rows"] == 1


def test_approved_attempts_stay_linked_after_their_proposal_and_dataset_files_disappear(platform):
    """Linking is decided from persisted pins, never by re-reading live files."""
    prepared = _training_success(platform)
    training_source = platform.catalog.data_dir / "research" / prepared.request_id / "source" / "workload.py"
    assert training_source.is_file()
    training_source.unlink()

    workspace, runtime, _, etc_request = etc_harness._create_proposal(platform)
    with etc_harness._client(platform) as client:
        approved = etc_harness._approve(client, workspace.id, etc_request)
        assert approved.status_code == 202, approved.text
        etc_run_id = approved.json()["id"]
        platform._process_submission(runtime, runtime.jobs.dequeue(kind="run.submit", require_execution=True))
    dataset = platform.catalog.data_dir / "datasets" / "proposal-fixture.csv"
    assert dataset.is_file()
    dataset.unlink()

    with training_harness._client(platform) as client:
        training_report = _get(client, prepared.workspace.id, prepared.request_id).json()
        etc_report = _get(client, workspace.id, etc_request).json()
    training_attempt = training_report["attempts"][0]
    assert training_attempt["run_id"] == prepared.run_id and training_attempt["measured"] is True
    assert training_attempt["metric"]["value"] == prepared.run.metrics["mse"]
    assert training_attempt["reasons"] == []
    etc_attempt = etc_report["attempts"][0]
    assert etc_attempt["run_id"] == etc_run_id and etc_attempt["status"] == "SUCCEEDED"
    assert etc_attempt["reasons"] == ["outputs_only_task_has_no_registered_score"]
    assert etc_attempt["artifacts"]["missing_required_kinds"] == []


def test_a_resumed_child_attempt_stays_linked_and_reports_its_own_measurement(platform):
    """A checkpoint-resume child copies its parent's frozen pins and stays an attempt."""
    prepared, parent_id, parent = training_harness._stopped_failed_proposal(platform)
    workspace, runtime = prepared.workspace, prepared.runtime
    with training_harness._client(platform) as client:
        resumed = training_harness._resume(client, workspace.id, parent_id, steps=5,
                                           key="measured-report-resume-child")
        assert resumed.status_code == 202, resumed.text
        child_id = resumed.json()["id"]
        child = training_harness._run_queued(platform, runtime, child_id)
        assert child.status == RunStatus.SUCCEEDED, child.error_message
        payload = _get(client, workspace.id, prepared.request_id).json()
    by_id = {attempt["run_id"]: attempt for attempt in payload["attempts"]}
    assert set(by_id) == {parent_id, child_id} and payload["page"]["returned"] == 2
    assert payload["integrity"]["unlinked_mismatched_rows"] == 0
    assert by_id[parent_id]["status"] == "FAILED" and by_id[parent_id]["metric"] is None
    child_attempt = by_id[child_id]
    assert child_attempt["provenance"]["request_id"] == prepared.request_id
    assert child_attempt["measured"] is True and child_attempt["metric"]["value"] == child.metrics["mse"]
    assert child_attempt["artifacts"]["missing_required_kinds"] == []
    assert child_attempt["reasons"] == []


def test_empty_or_malformed_required_output_contract_never_manufactures_a_metric(platform):
    """An absent, empty or non-list required-output contract is not 'nothing required'."""
    prepared = _training_success(platform)
    runtime, workspace_id = prepared.runtime, prepared.workspace.id
    genuine = _execution_spec_of(runtime, prepared.run_id)
    declared_cases = {"absent": None, "empty": [], "text": "checkpoint", "number": 5,
                      "members": ["checkpoint", 7], "blank_member": ["checkpoint", " "],
                      "empty_schema": "schema"}
    rows = {}
    for name, declared in declared_cases.items():
        spec = deepcopy(genuine)
        if declared == "schema":
            spec["result_schema"] = {}
        else:
            schema = deepcopy(spec["result_schema"])
            if declared is None:
                schema.pop("required_artifact_kinds")
            else:
                schema["required_artifact_kinds"] = declared
            spec["result_schema"] = schema
        rows[name] = _contract_row(runtime, workspace_id, prepared.experiment.id, spec,
                                   request_key=f"contract-{name}")
    with training_harness._client(platform) as client:
        payload = _get(client, workspace_id, prepared.request_id).json()
    by_id = {attempt["run_id"]: attempt for attempt in payload["attempts"]}
    for name, run in rows.items():
        attempt = by_id[run.id]
        assert attempt["status"] == "SUCCEEDED", name
        assert attempt["metric"] is None and attempt["measured"] is False, name
        assert attempt["persisted_metric_claim"] == {"name": "mse", "value": 0.5, "all": {"mse": 0.5}}, name
        assert attempt["artifacts"]["required_kinds"] is None, name
        assert attempt["artifacts"]["missing_required_kinds"] is None, name
        assert "invalid_required_output_contract" in attempt["reasons"], name
        if name != "empty_schema":
            assert "success_claim_uncorroborated_by_collected_evidence" in attempt["reasons"], name
    # Only a wholly unreadable score schema makes the registered score unknown; a
    # malformed required-output list still leaves the registered metric contract
    # visible and never turns into a measurement.
    assert by_id[rows["empty_schema"].id]["scope"]["score_registered"] is False
    assert by_id[rows["empty_schema"].id]["scope"]["task_scope"] == "unknown"
    assert "unknown_or_malformed_score_contract" in by_id[rows["empty_schema"].id]["reasons"]
    assert "success_claim_uncorroborated_by_collected_evidence" not in by_id[rows["empty_schema"].id]["reasons"]
    for name in ("absent", "empty", "text", "number", "members", "blank_member"):
        assert by_id[rows[name].id]["scope"]["score_registered"] is True, name
        assert by_id[rows[name].id]["scope"]["task_scope"] == "scored_training", name
    assert by_id[prepared.run_id]["measured"] is True


def test_malformed_artifact_digest_or_size_is_never_corroboration(platform):
    """The receipt of every required artifact must be well formed, not merely present."""
    prepared = _training_success(platform)
    runtime, workspace_id = prepared.runtime, prepared.workspace.id
    genuine = _execution_spec_of(runtime, prepared.run_id)
    cases = {
        "digest": (("checkpoint", "not-a-digest", 128), ("report", "c" * 64, 256)),
        "empty_digest": (("checkpoint", "", 128), ("report", "c" * 64, 256)),
        "negative_size": (("checkpoint", "b" * 64, 128), ("report", "c" * 64, -1)),
        "fractional_size": (("checkpoint", "b" * 64, 128), ("report", "c" * 64, 128.5)),
        "oversized": (("checkpoint", "b" * 64, 100_000_001), ("report", "c" * 64, 256)),
    }
    rows = {name: _contract_row(runtime, workspace_id, prepared.experiment.id, genuine,
                                request_key=f"metadata-{name}", artifacts=artifacts)
            for name, artifacts in cases.items()}
    with training_harness._client(platform) as client:
        payload = _get(client, workspace_id, prepared.request_id).json()
    by_id = {attempt["run_id"]: attempt for attempt in payload["attempts"]}
    for name, run in rows.items():
        attempt = by_id[run.id]
        assert attempt["metric"] is None and attempt["measured"] is False, name
        assert attempt["artifacts"]["missing_required_kinds"] == [], name
        assert "required_artifact_metadata_invalid" in attempt["reasons"], name
        assert "success_claim_uncorroborated_by_collected_evidence" in attempt["reasons"], name
    assert by_id[prepared.run_id]["measured"] is True


def test_malformed_or_empty_collection_receipt_is_never_corroboration(platform):
    """A success row plus a claimed score is not evidence until its receipt is complete."""
    prepared = _training_success(platform)
    runtime, workspace_id = prepared.runtime, prepared.workspace.id
    genuine = _execution_spec_of(runtime, prepared.run_id)
    receipts = {
        "no_receipt": None,
        "empty_handle": ("SUCCEEDED", "", "a" * 64, "fixtures/bundle"),
        "bad_manifest": ("SUCCEEDED", "fixture-handle", "zz", "fixtures/bundle"),
        "no_bundle": ("SUCCEEDED", "fixture-handle", "a" * 64, ""),
        "failed_receipt": ("FAILED", "fixture-handle", "a" * 64, "fixtures/bundle"),
    }
    rows = {name: _contract_row(runtime, workspace_id, prepared.experiment.id, genuine,
                                request_key=f"receipt-{name}", receipt=receipt)
            for name, receipt in receipts.items()}
    with training_harness._client(platform) as client:
        payload = _get(client, workspace_id, prepared.request_id).json()
    by_id = {attempt["run_id"]: attempt for attempt in payload["attempts"]}
    for name, run in rows.items():
        attempt = by_id[run.id]
        assert attempt["status"] == "SUCCEEDED", name
        assert attempt["metric"] is None and attempt["measured"] is False, name
        assert attempt["persisted_metric_claim"] is not None, name
    assert "no_collected_execution_record" in by_id[rows["no_receipt"].id]["reasons"]
    for name in ("empty_handle", "bad_manifest", "no_bundle"):
        assert "collected_execution_receipt_metadata_invalid" in by_id[rows[name].id]["reasons"], name
    failed = by_id[rows["failed_receipt"].id]
    assert failed["collected_evidence"]["state"] == "FAILED"
    assert "collected_execution_record_not_successful" in failed["reasons"]
    assert by_id[prepared.run_id]["measured"] is True


def test_a_contradictory_persisted_failure_message_is_never_upgraded(platform):
    """A success row that also records a failure message is never measured here."""
    prepared = _training_success(platform)
    runtime, workspace_id = prepared.runtime, prepared.workspace.id
    contradictory = _contract_row(runtime, workspace_id, prepared.experiment.id,
                                  _execution_spec_of(runtime, prepared.run_id),
                                  request_key="contradictory-row",
                                  error_message="local process reported a failure after the success claim")
    with training_harness._client(platform) as client:
        payload = _get(client, workspace_id, prepared.request_id).json()
    by_id = {attempt["run_id"]: attempt for attempt in payload["attempts"]}
    attempt = by_id[contradictory.id]
    assert attempt["status"] == "SUCCEEDED" and attempt["metric"] is None and attempt["measured"] is False
    assert "run_records_a_failure_message" in attempt["reasons"]
    assert by_id[prepared.run_id]["measured"] is True and by_id[prepared.run_id]["reasons"] == []


def test_comparison_requires_corroborated_evidence_for_both_operands(platform):
    """A status with a bare score is not evidence that a comparison could execute."""
    prepared = _training_success(platform)
    runtime, workspace_id, request_id = prepared.runtime, prepared.workspace.id, prepared.request_id
    status_only = _contract_row(runtime, workspace_id, prepared.experiment.id,
                                _execution_spec_of(runtime, prepared.run_id),
                                request_key="status-only-attempt", receipt=None, artifacts=())
    with training_harness._client(platform) as client:
        uncorroborated = _get(client, workspace_id, request_id, reference_run_id=prepared.run_id).json()
        uncorroborated_only = _get(client, workspace_id, request_id, reference_run_id=status_only.id).json()
    by_id = {attempt["run_id"]: attempt for attempt in uncorroborated["attempts"]}
    attempt = by_id[status_only.id]
    assert attempt["status"] == "SUCCEEDED" and attempt["metric"] is None and attempt["measured"] is False
    assert attempt["comparison"]["state"] == "not_comparable" and attempt["comparison"]["verdict"] is None
    assert "corroborated by their collected evidence" in attempt["comparison"]["reason"]
    # The genuine measured attempt is still comparable with a genuine reference.
    assert by_id[prepared.run_id]["comparison"]["state"] == "self_reference"
    # A status-only reference never produces a verdict for the genuine attempt.
    genuine = {item["run_id"]: item for item in uncorroborated_only["attempts"]}[prepared.run_id]
    assert genuine["comparison"]["state"] == "not_comparable"
    assert genuine["comparison"]["verdict"] is None
    assert "corroborated by their collected evidence" in genuine["comparison"]["reason"]
    assert uncorroborated_only["comparison"]["state"] == "no_comparable_attempt"


def test_required_artifacts_beyond_the_first_page_are_found(platform):
    """Required outputs collected after the first page are found, not called missing."""
    prepared, run, run_id = _real_filler_attempt(platform, 150, "measured-report-filler-page")
    runtime, workspace_id = prepared.runtime, prepared.workspace.id
    # The 150 decoys are collected first, so the required checkpoint and report are
    # provably not on the first bounded page of the inventory order.
    _restamp_decoys(platform.catalog.workspace_path(workspace_id), run_id, decoy_kind="filler",
                    stamp="2000-01-01T00:00:00+00:00")
    stored = prepared.runtime.workbench.artifacts(run_id, 0, 500)
    first_page = prepared.runtime.workbench.artifacts(run_id, 0, 100)
    assert len(stored) > 100 and len(first_page) == 100
    assert "checkpoint" not in {item["kind"] for item in first_page}
    before = (_run_snapshot(runtime, workspace_id), _db_counts(platform.catalog.workspace_path(workspace_id)),
              _request_snapshot(runtime, workspace_id, prepared.request_id))
    with training_harness._client(platform) as client:
        payload = _get(client, workspace_id, prepared.request_id).json()
    after = (_run_snapshot(runtime, workspace_id), _db_counts(platform.catalog.workspace_path(workspace_id)),
             _request_snapshot(runtime, workspace_id, prepared.request_id))
    # The multi-page inventory read is a pure read of every table it touches.
    assert before == after
    attempt = payload["attempts"][0]
    assert attempt["run_id"] == run_id and attempt["status"] == "SUCCEEDED"
    assert attempt["measured"] is True and attempt["metric"]["value"] == run.metrics["mse"]
    assert attempt["artifacts"]["required_kinds"] == ["checkpoint", "report"]
    assert attempt["artifacts"]["missing_required_kinds"] == []
    assert attempt["artifacts"]["inventory_complete"] is True
    assert attempt["collected_evidence"]["artifacts_truncated"] is False
    kinds = [item["kind"] for item in attempt["artifacts"]["items"]]
    assert kinds == [item["kind"] for item in stored]
    assert kinds.index("checkpoint") > 100 and kinds.index("report") > 100


def test_a_capped_artifact_inventory_never_claims_missing_or_complete_evidence(platform):
    """Past the explicit bound the inventory is incomplete, so nothing is claimed."""
    prepared, run, run_id = _real_filler_attempt(platform, 520, "measured-report-filler-cap")
    # Decoys first: the 500-row bound stops before the genuinely collected
    # checkpoint and report, which is exactly the incomplete case.
    _restamp_decoys(platform.catalog.workspace_path(prepared.workspace.id), run_id, decoy_kind="filler",
                    stamp="2000-01-01T00:00:00+00:00")
    with training_harness._client(platform) as client:
        payload = _get(client, prepared.workspace.id, prepared.request_id).json()
    attempt = payload["attempts"][0]
    assert attempt["status"] == "SUCCEEDED" and attempt["measured"] is False and attempt["metric"] is None
    assert attempt["persisted_metric_claim"]["value"] == run.metrics["mse"]
    assert attempt["artifacts"]["inventory_complete"] is False
    assert attempt["artifacts"]["inventory_limit"] == 500
    assert attempt["artifacts"]["missing_required_kinds"] is None
    assert attempt["collected_evidence"]["artifacts_truncated"] is True
    assert "artifact_inventory_incomplete" in attempt["reasons"]
    assert "missing_required_artifact_kinds" not in attempt["reasons"]
    assert len(attempt["artifacts"]["items"]) == 500
    # The required rows really exist past the bound; they are simply never claimed.
    tail = prepared.runtime.workbench.artifacts(run_id, 500, 100)
    assert {"checkpoint", "report"}.issubset({item["kind"] for item in tail})


def test_memory_and_sqlite_lookups_agree_on_workspace_scope_and_cursor(platform):
    """The global in-memory adapter and the session-bound SQLite adapter must agree
    for identical request pins, identical timestamps and the same cursor."""
    request_id = "req_" + "b" * 32
    stamp = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    runtimes, runs = {}, {}
    for label in ("a", "b"):
        workspace = platform.workspaces.create(name=f"Parity {label}", slug=f"measured-parity-{label}-{uuid4().hex}",
                                               actor_id="local-user")
        runtime = platform.workspace(workspace.id)
        experiment = runtime.experiments.create(workspace_id=workspace.id, name=f"Parity baseline {label}",
                                                objective="Parity", actor_id="local-user", config={})
        runtimes[label] = (runtime, workspace.id, experiment.id)
        runs[label] = _pinned_run(runtime, workspace.id, experiment.id, request_id,
                                  run_id=f"run_parity_{label}", created_at=stamp)
    # A second row in the first workspace with the same timestamp and pin.
    runtime_a, workspace_a, experiment_a = runtimes["a"]
    runs["a2"] = _pinned_run(runtime_a, workspace_a, experiment_a, request_id,
                             run_id="run_parity_a2", created_at=stamp)
    memory = InMemoryRunRepository()
    for run in runs.values():
        memory.save(run)
    expected = {
        "a": ["run_parity_a", "run_parity_a2"],
        "b": ["run_parity_b"],
    }
    for label in ("a", "b"):
        workspace_id = runtimes[label][1]
        for repo, kind in ((runtimes[label][0].run_repository, "sqlite"), (memory, "memory")):
            listed = [run.id for run in repo.list_for_research_request(request_id, workspace_id=workspace_id)]
            assert listed == expected[label], (label, kind)
            first = repo.list_for_research_request(request_id, workspace_id=workspace_id, limit=1)
            assert [run.id for run in first] == expected[label][:1], (label, kind)
    cursor = (stamp.isoformat(), "run_parity_a")
    for repo, kind in ((runtime_a.run_repository, "sqlite"), (memory, "memory")):
        page = repo.list_for_research_request(request_id, workspace_id=workspace_a, after=cursor, limit=10)
        assert [run.id for run in page] == ["run_parity_a2"], kind
        assert repo.list_for_research_request(request_id, workspace_id="ws_" + "f" * 32) == [], kind


def test_an_in_memory_foreign_reference_is_never_read(platform):
    """A global in-memory adapter can hold another workspace's run; it is never read."""
    prepared = _training_success(platform)
    memory = InMemoryRunRepository()
    foreign_workspace = "ws_" + "e" * 32
    foreign = Run(workspace_id=foreign_workspace, experiment_id=prepared.experiment.id, provider="local",
                  requested_by="local-user",
                  spec_snapshot={"execution_spec": {"workspace_id": foreign_workspace,
                                                    "research_proposal": {"request_id": prepared.request_id,
                                                                          "approved_by": "local-user"}}})
    memory.save(foreign)
    reports = ResearchExecutionReports(prepared.workspace.id, prepared.runtime.workbench, memory,
                                       prepared.runtime.workbench)
    with pytest.raises(NotFoundError):
        reports.build(prepared.request_id, reference_run_id=foreign.id)
    payload = reports.build(prepared.request_id)
    assert payload["attempts"] == [] and payload["page"]["returned"] == 0
    assert payload["page"]["next_after"] is None
    assert foreign.id not in json.dumps(payload)


def test_scope_flags_follow_the_frozen_contract_not_declared_strings(platform):
    """A declared synthetic-data text is not proof, and a Processing declaration
    never yields an official score."""
    workspace, runtime, experiment, request_id = etc_harness._create_proposal(platform, official_score=True)
    request = runtime.workbench.get_request(workspace.id, request_id)
    source_sha = hashlib.sha256(b"fixture workload source").hexdigest()
    spec = {
        "notebook_type": "ETC", "task_subtype": "Processing", "recipe": "etc.processing_csv",
        "workspace_id": workspace.id, "experiment_id": request["baseline_id"],
        "source_sha256": source_sha, "source_files": [], "dependencies": [],
        "data_spec": request["data_spec"], "data_path": "agent_platform/data/proposal-fixture.csv",
        "data_path_sha256": request["data_spec"]["sha256"],
        "evaluation": {"synthetic_data_policy": "explicitly synthetic; not competition evidence"},
        "result_schema": {"kind": "etc-task-output", "task_subtype": "Processing",
                          "required_artifact_kinds": ["dataset", "summary", "report"], "metrics_allowed": False},
        "research_proposal": {"request_id": request_id, "approved_by": request["created_by"],
                              "context_sha256": request["context_sha256"],
                              "diff_sha256": request["diff_sha256"], "source_sha256": source_sha,
                              "data_sha256": request["data_spec"]["sha256"]},
    }
    row = _contract_row(runtime, workspace.id, experiment.id, spec, request_key="declared-scope",
                        artifacts=(("dataset", "a" * 64, 10), ("summary", "b" * 64, 10),
                                   ("report", "c" * 64, 10)))
    with etc_harness._client(platform) as client:
        payload = _get(client, workspace.id, request_id).json()
    attempt = payload["attempts"][0]
    assert attempt["run_id"] == row.id
    assert attempt["scope"]["data"] == "pinned_file"
    assert attempt["scope"]["official_score"] is False
    assert attempt["scope"]["score_registered"] is False
    assert attempt["scope"]["task_scope"] == "outputs_only"
    assert "official_score_declaration_not_supported" in attempt["reasons"]
    assert attempt["metric"] is None and attempt["measured"] is False


def test_a_persisted_metric_too_large_for_a_real_measurement_is_never_a_score(platform):
    """A huge persisted integer is not a finite measurement and must not raise."""
    prepared = _training_success(platform)
    runtime, workspace_id = prepared.runtime, prepared.workspace.id
    row = _contract_row(runtime, workspace_id, prepared.experiment.id,
                        _execution_spec_of(runtime, prepared.run_id),
                        request_key="huge-metric", metrics=None)
    stored = runtime.runs.require(row.id)
    stored.metrics = {"mse": 10 ** 400}
    stored.primary_metric_name = "mse"
    stored.primary_metric_value = 10 ** 400
    runtime.run_repository.save(stored)
    with training_harness._client(platform) as client:
        response = _get(client, workspace_id, prepared.request_id)
        assert response.status_code == 200, response.text
        payload = response.json()
    by_id = {attempt["run_id"]: attempt for attempt in payload["attempts"]}
    attempt = by_id[row.id]
    assert attempt["metric"] is None and attempt["measured"] is False
    assert attempt["persisted_metric_claim"] is None
    assert "success_without_registered_finite_metric" in attempt["reasons"]
    assert by_id[prepared.run_id]["measured"] is True


def test_a_measured_score_must_be_the_frozen_registered_metric(platform):
    """A persisted primary metric that is not the frozen evaluation metric, has no
    entry in the persisted map, or contradicts that entry is never measured.

    Every row here is a labelled persisted-contract fixture: it stages an otherwise
    complete collection (receipt plus required artifacts) whose metric fields were
    written directly, which is exactly the bad row this rule must refuse.
    """
    prepared = _training_success(platform)
    runtime, workspace_id = prepared.runtime, prepared.workspace.id
    genuine = _execution_spec_of(runtime, prepared.run_id)
    bad_rows = {
        # The frozen evaluation registers mse; the row claims another persisted metric.
        "wrong_primary_name": ("accuracy", 0.9, {"accuracy": 0.9, "mse": 0.5}),
        # The registered metric has no entry in the persisted map at all.
        "missing_registered_entry": ("mse", 0.5, {"accuracy": 0.9}),
        # The persisted primary value contradicts the map entry for that metric.
        "contradictory_primary_value": ("mse", 0.75, {"mse": 0.5}),
    }
    rows = {name: _contract_row(runtime, workspace_id, prepared.experiment.id, genuine,
                                request_key=f"metric-{name}", metrics=None, metric_row=metric_row)
            for name, metric_row in bad_rows.items()}
    with training_harness._client(platform) as client:
        payload = _get(client, workspace_id, prepared.request_id).json()
        corrupted = _get(client, workspace_id, prepared.request_id,
                         reference_run_id=rows["wrong_primary_name"].id).json()
    by_id = {attempt["run_id"]: attempt for attempt in payload["attempts"]}
    for name, run in rows.items():
        attempt = by_id[run.id]
        assert attempt["status"] == "SUCCEEDED", name
        assert attempt["metric"] is None and attempt["measured"] is False, name
        assert "persisted_metric_claim_mismatches_frozen_evaluation" in attempt["reasons"], name
        # The claim is still reported exactly as persisted, for honest diagnosis.
        assert attempt["persisted_metric_claim"] == {"name": bad_rows[name][0], "value": bad_rows[name][1],
                                                     "all": bad_rows[name][2]}, name
        assert attempt["scope"]["score_registered"] is True, name
    # A corrupted reference can never produce a verdict, for any operand.
    assert corrupted["comparison"]["state"] == "no_comparable_attempt"
    assert corrupted["comparison"]["verdicts"] == []
    for attempt in corrupted["attempts"]:
        assert attempt["comparison"]["verdict"] is None, attempt["run_id"]
    genuine_attempt = {item["run_id"]: item for item in corrupted["attempts"]}[prepared.run_id]
    assert genuine_attempt["comparison"]["state"] == "not_comparable"
    assert genuine_attempt["comparison"]["reference_run_id"] == rows["wrong_primary_name"].id
    # The genuine measured attempt of the same request is unaffected.
    assert by_id[prepared.run_id]["measured"] is True
    assert by_id[prepared.run_id]["metric"]["name"] == "mse"
    assert by_id[prepared.run_id]["metric"]["value"] == prepared.run.metrics["mse"]


def test_genuine_registered_metrics_stay_measured_including_an_exact_zero(platform):
    """One real local CPU success whose frozen evaluation registers two metrics: the
    registered primary is exactly 0.0 and the persisted map also holds a second
    registered measurement. Neither fact may disturb the measured score, and the
    second measurement may never substitute for the registered one."""
    zero_source = training_harness._training_source(
        measurements='{"mse": mse, "rmse": 1.0 + mse ** 0.5}').replace("target = 2.0", "target = 0.0")
    assert "target = 0.0" in zero_source
    prepared = training_harness._prepare_training_proposal(
        platform, evaluation={**training_harness.SYNTHETIC_EVALUATION, "metrics": ["mse", "rmse"]},
        source=zero_source)
    with training_harness._client(platform) as client:
        approved = training_harness._approve(client, prepared.workspace.id, prepared.request_id,
                                             "metric-exact-zero")
        assert approved.status_code == 202, approved.text
        run_id = approved.json()["id"]
    run = training_harness._run_queued(platform, prepared.runtime, run_id)
    assert run.status == RunStatus.SUCCEEDED, run.error_message
    assert run.metrics == {"mse": 0.0, "rmse": 1.0}
    assert run.primary_metric_name == "mse" and run.primary_metric_value == 0.0
    with training_harness._client(platform) as client:
        payload = _get(client, prepared.workspace.id, prepared.request_id).json()
    attempt = payload["attempts"][0]
    assert attempt["measured"] is True and attempt["reasons"] == []
    assert attempt["metric"] == {"name": "mse", "value": 0.0, "all": {"mse": 0.0, "rmse": 1.0}}
    assert attempt["persisted_metric_claim"] == attempt["metric"]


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
