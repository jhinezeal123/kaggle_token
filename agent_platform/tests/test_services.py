from agent_platform.application.collaboration_service import CollaborationService
from agent_platform.application.experiment_service import ExperimentService
from agent_platform.application.run_service import RunService
from agent_platform.application.workspace_service import WorkspaceService
from agent_platform.domain.enums import RunStatus
from agent_platform.ports.errors import ConflictError
import pytest
from agent_platform.infrastructure.memory import (
    InMemoryCommentRepository, InMemoryEventStore, InMemoryExperimentRepository,
    InMemoryJobQueue, InMemoryRunRepository, InMemoryWorkspaceRepository,
)


def build_services():
    events = InMemoryEventStore()
    workspaces = WorkspaceService(InMemoryWorkspaceRepository(), events)
    experiments = ExperimentService(InMemoryExperimentRepository(), events)
    run_repo = InMemoryRunRepository()
    jobs = InMemoryJobQueue()
    runs = RunService(run_repo, experiments, jobs, events)
    collaboration = CollaborationService(InMemoryCommentRepository(), runs, events)
    return events, workspaces, experiments, runs, collaboration, jobs


def test_launch_run_creates_queue_record():
    _, workspaces, experiments, runs, _, jobs = build_services()
    ws = workspaces.create(name="Comp", slug="comp", actor_id="alice")
    exp = experiments.create(workspace_id=ws.id, name="baseline", objective="score", actor_id="alice")
    experiments.attach_code(exp.id, code_ref="abc123", notebook_path="/tmp/notebook", actor_id="alice")

    run = runs.launch(exp.id, provider="kaggle", actor_id="alice", account_ref="acct-a")

    assert run.status == RunStatus.QUEUED
    job = jobs.dequeue()
    assert job is not None
    assert job.kind == "run.submit"
    assert job.payload["run_id"] == run.id


def test_heartbeat_and_comment_are_recorded():
    events, workspaces, experiments, runs, collaboration, _ = build_services()
    ws = workspaces.create(name="Comp", slug="comp", actor_id="alice")
    exp = experiments.create(workspace_id=ws.id, name="e", objective="score", actor_id="alice")
    experiments.attach_code(exp.id, code_ref="abc", notebook_path="/tmp/n", actor_id="alice")
    run = runs.launch(exp.id, provider="kaggle", actor_id="alice")

    run = runs.heartbeat(
        run.id,
        progress=0.5,
        eta_seconds=120,
        metrics={"cv": 0.82},
        primary_metric="cv",
    )
    comment = collaboration.comment_on_run(run.id, author_id="bob", body="validating full fold")

    assert run.status == RunStatus.RUNNING
    assert run.progress == 0.5
    assert run.primary_metric_value == 0.82
    assert comment.body == "validating full fold"
    assert any(e.event_type == "comment.created" for e in events.list(ws.id))


def test_memory_queue_preserves_the_deduplication_contract():
    queue = InMemoryJobQueue()
    first = queue.enqueue("run.submit", {"run_id": "one"}, dedup_key="one")
    assert queue.enqueue("run.submit", {"run_id": "one"}, dedup_key="one").id == first.id
    with pytest.raises(ConflictError):
        queue.enqueue("run.submit", {"run_id": "two"}, dedup_key="one")
    queue.ack(queue.dequeue())
    assert queue.dequeue() is None
    assert queue.enqueue("run.submit", {"run_id": "one"}, dedup_key="one").id == first.id


def test_memory_queue_contract_quarantines_uncertain_submission():
    _, workspaces, experiments, runs, _, jobs = build_services()
    ws = workspaces.create(name="Comp", slug="comp", actor_id="alice")
    exp = experiments.create(workspace_id=ws.id, name="e", objective="score", actor_id="alice")
    experiments.attach_code(exp.id, code_ref="abc", notebook_path="fixture.ipynb", actor_id="alice")
    run = runs.launch(exp.id, provider="local", actor_id="alice")
    assert jobs.dequeue().payload["run_id"] == run.id
    runs.mark_submission_uncertain(run.id, reason="possible external launch")
    assert jobs.dequeue() is None


def test_memory_queue_stale_claim_cannot_revive_quarantined_submit():
    queue = InMemoryJobQueue()
    queue.enqueue("run.submit", {"run_id": "run-1"})
    stale_claim = queue.dequeue()
    queue.quarantine_submission("run-1", "submission may have reached provider")
    with pytest.raises(ConflictError, match="lease"):
        queue.fail(stale_claim, "late worker exception", retry=True)
    assert queue.dequeue() is None


def test_memory_queue_generic_submit_failure_is_not_retried():
    queue = InMemoryJobQueue()
    queue.enqueue("run.submit", {"run_id": "run-2"})
    claim = queue.dequeue()
    queue.fail(claim, "ambiguous external response", retry=True)
    assert queue.dequeue() is None
