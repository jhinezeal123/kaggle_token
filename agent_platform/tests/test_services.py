from agent_platform.application.experiment_service import ExperimentService
from agent_platform.application.run_service import RunService
from agent_platform.application.workspace_service import WorkspaceService
from agent_platform.domain.enums import RunStatus
from agent_platform.infrastructure.memory import (
    InMemoryEventStore, InMemoryExperimentRepository, InMemoryJobQueue,
    InMemoryRunRepository, InMemoryWorkspaceRepository,
)


def test_launch_run_creates_queue_record():
    events = InMemoryEventStore()
    workspaces = WorkspaceService(InMemoryWorkspaceRepository(), events)
    experiments = ExperimentService(InMemoryExperimentRepository(), events)
    run_repo = InMemoryRunRepository()
    jobs = InMemoryJobQueue()
    runs = RunService(run_repo, experiments, jobs, events)

    ws = workspaces.create(name="Comp", slug="comp", actor_id="alice")
    exp = experiments.create(workspace_id=ws.id, name="baseline", objective="score", actor_id="alice")
    experiments.attach_code(exp.id, code_ref="abc123", notebook_path="/tmp/notebook", actor_id="alice")

    run = runs.launch(exp.id, provider="kaggle", actor_id="alice", account_ref="acct-a")

    assert run.status == RunStatus.QUEUED
    job = jobs.dequeue()
    assert job is not None
    assert job.kind == "run.submit"
    assert job.payload["run_id"] == run.id
