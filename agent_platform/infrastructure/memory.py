from __future__ import annotations

from collections import deque
from copy import deepcopy
from threading import Lock

from agent_platform.domain.enums import RunStatus
from agent_platform.domain.events import DomainEvent
from agent_platform.ports.jobs import Job
from agent_platform.ports.errors import ConflictError


class _Repo:
    def __init__(self) -> None:
        self._items = {}
        self._lock = Lock()

    def save(self, value):
        with self._lock:
            self._items[value.id] = deepcopy(value)
        return value

    def get(self, key):
        with self._lock:
            value = self._items.get(key)
            return deepcopy(value) if value is not None else None

    def _values(self):
        with self._lock:
            return [deepcopy(v) for v in self._items.values()]


class InMemoryWorkspaceRepository(_Repo):
    def list(self):
        return sorted(self._values(), key=lambda x: x.created_at)


class InMemoryIdeaRepository(_Repo):
    def list(self, workspace_id: str):
        return [x for x in self._values() if x.workspace_id == workspace_id]


class InMemoryExperimentRepository(_Repo):
    def list(self, workspace_id: str, *, limit: int = 100):
        rows = [x for x in self._values() if x.workspace_id == workspace_id]
        return sorted(rows, key=lambda x: x.created_at, reverse=True)[:limit]


class InMemoryRunRepository(_Repo):
    def find_by_request_key(self, request_key):
        return next((x for x in self._values() if x.request_key == request_key), None)

    def list(self, *, workspace_id=None, status: RunStatus | None = None, limit: int = 100):
        rows = self._values()
        if workspace_id is not None:
            rows = [x for x in rows if x.workspace_id == workspace_id]
        if status is not None:
            rows = [x for x in rows if x.status == status]
        return sorted(rows, key=lambda x: x.created_at, reverse=True)[:limit]


class InMemoryArtifactRepository(_Repo):
    def list_for_run(self, run_id: str):
        return [x for x in self._values() if x.run_id == run_id]


class InMemoryCommentRepository(_Repo):
    def list_for_run(self, run_id: str):
        return [x for x in self._values() if x.run_id == run_id]


class InMemoryAgentTaskRepository(_Repo):
    pass


class InMemoryEventStore:
    def __init__(self) -> None:
        self._events: list[DomainEvent] = []
        self._lock = Lock()
        self._sequence = 0

    def publish(self, event: DomainEvent) -> DomainEvent:
        with self._lock:
            self._sequence += 1
            stored = deepcopy(event)
            stored.sequence = self._sequence
            self._events.append(stored)
        event.sequence = stored.sequence
        return event

    def list(self, workspace_id: str, *, after_sequence: int = 0, limit: int = 200):
        with self._lock:
            rows = [
                deepcopy(x) for x in self._events
                if x.workspace_id == workspace_id and (x.sequence or 0) > after_sequence
            ]
        return rows[:limit]


class InMemoryJobQueue:
    def __init__(self) -> None:
        self._pending = deque()
        self._inflight: dict[str, Job] = {}
        self._deduplicated: dict[str, Job] = {}
        self._lock = Lock()

    def enqueue(self, kind: str, payload: dict, *, dedup_key: str | None = None) -> Job:
        job = Job(kind=kind, payload=deepcopy(payload))
        with self._lock:
            if dedup_key is not None:
                prior = self._deduplicated.get(dedup_key)
                if prior:
                    if prior.kind != kind or prior.payload != payload:
                        raise ConflictError("Job deduplication key used for a different operation")
                    return deepcopy(prior)
                self._deduplicated[dedup_key] = deepcopy(job)
            self._pending.append(job)
        return job

    def dequeue(self) -> Job | None:
        with self._lock:
            if not self._pending:
                return None
            job = self._pending.popleft()
            job.attempts += 1
            self._inflight[job.id] = job
            return job

    def ack(self, job: Job) -> None:
        with self._lock:
            self._inflight.pop(job.id, None)

    def fail(self, job: Job, error: str, *, retry: bool = True) -> None:
        with self._lock:
            self._inflight.pop(job.id, None)
            job.last_error = error
            if retry:
                self._pending.append(job)
