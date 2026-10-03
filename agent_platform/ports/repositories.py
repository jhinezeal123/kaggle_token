from __future__ import annotations

from typing import Any, Protocol, Sequence

from agent_platform.domain.entities import AgentTask, Artifact, Comment, Experiment, Idea, Run, Workspace
from agent_platform.domain.enums import RunStatus


class WorkspaceRepository(Protocol):
    def save(self, value: Workspace) -> Workspace: ...
    def get(self, workspace_id: str) -> Workspace | None: ...
    def list(self) -> Sequence[Workspace]: ...


class IdeaRepository(Protocol):
    def save(self, value: Idea) -> Idea: ...
    def get(self, idea_id: str) -> Idea | None: ...
    def list(self, workspace_id: str) -> Sequence[Idea]: ...


class ExperimentRepository(Protocol):
    def save(self, value: Experiment) -> Experiment: ...
    def get(self, experiment_id: str) -> Experiment | None: ...
    def list(self, workspace_id: str, *, limit: int = 100) -> Sequence[Experiment]: ...


class RunRepository(Protocol):
    def save(self, value: Run) -> Run: ...
    def get(self, run_id: str) -> Run | None: ...
    def find_by_request_key(self, request_key: str) -> Run | None: ...
    def list_for_research_request(self, request_id: str, *, workspace_id: str,
                                  after: tuple[str, str] | None = None,
                                  limit: int = 25) -> Sequence[Run]:
        """Runs whose frozen proposal pins one request, scoped to ``workspace_id``.

        The workspace is an explicit argument because one in-memory adapter serves
        every workspace, while the SQLite adapter is bound to one session: both
        must return the same rows for the same arguments. A row of another
        workspace is never returned and never becomes a cursor.
        """
        ...
    def list(self, *, workspace_id: str | None = None, status: RunStatus | None = None, limit: int = 100) -> Sequence[Run]: ...
    def list_page(self, *, after: tuple[str, str] | None = None, limit: int = 25) -> Sequence[Run]: ...


def research_proposal_request_id(spec_snapshot: Any) -> str | None:
    """The frozen research-proposal request id declared by one persisted run snapshot.

    A run's ``spec_snapshot`` is immutable after launch, so
    ``execution_spec.research_proposal.request_id`` is the authoritative one-way
    relation from an owner-approved attempt back to the request whose saved
    proposal it executed. A snapshot that declares nothing usable returns
    ``None``: such a run is never linked by experiment, timing or title guessing.
    """
    spec = spec_snapshot.get("execution_spec") if isinstance(spec_snapshot, dict) else None
    proposal = spec.get("research_proposal") if isinstance(spec, dict) else None
    if not isinstance(proposal, dict):
        return None
    request_id = proposal.get("request_id")
    return request_id if isinstance(request_id, str) and request_id else None


class ArtifactRepository(Protocol):
    def save(self, value: Artifact) -> Artifact: ...
    def list_for_run(self, run_id: str) -> Sequence[Artifact]: ...


class CommentRepository(Protocol):
    def save(self, value: Comment) -> Comment: ...
    def list_for_run(self, run_id: str, after: int = 0, limit: int = 100) -> Sequence[Comment]: ...


class AgentTaskRepository(Protocol):
    def save(self, value: AgentTask) -> AgentTask: ...
    def get(self, task_id: str) -> AgentTask | None: ...
