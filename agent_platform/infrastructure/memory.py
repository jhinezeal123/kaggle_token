from __future__ import annotations

from collections import deque
from copy import deepcopy
from threading import Lock
from uuid import uuid4

from agent_platform.domain.enums import RunStatus
from agent_platform.domain.events import DomainEvent
from agent_platform.ports.jobs import Job
from agent_platform.ports.errors import ConflictError
from agent_platform.ports.repositories import research_proposal_request_id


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

    def list_for_research_request(self, request_id, *, workspace_id, after=None, limit: int = 25):
        """Same frozen-provenance lookup, workspace scope and cursor semantics as SQLite."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Run page size must be between 1 and 100")
        rows = [x for x in self._values()
                if x.workspace_id == workspace_id and research_proposal_request_id(x.spec_snapshot) == request_id]
        rows.sort(key=lambda x: (x.created_at, x.id))
        if after is not None:
            created_at, run_id = after
            rows = [x for x in rows if (x.created_at.isoformat(), x.id) > (created_at, run_id)]
        return rows[:limit]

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
    def list_for_run(self, run_id: str, after: int = 0, limit: int = 100):
        if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("Comment page bounds are invalid")
        return [x for x in self._values() if x.run_id == run_id][after:after + limit]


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

    def list(self, workspace_id: str, *, after_sequence: int = 0, limit: int = 200, aggregate_id: str | None = None):
        with self._lock:
            rows = [
                deepcopy(x) for x in self._events
                if x.workspace_id == workspace_id and (x.sequence or 0) > after_sequence
                and (aggregate_id is None or x.aggregate_id == aggregate_id)
            ]
        return rows[:limit]


class InMemoryJobQueue:
    def __init__(self) -> None:
        self._pending = deque()
        self._inflight: dict[str, Job] = {}
        self._quarantined: dict[str, Job] = {}
        self._failed: dict[str, Job] = {}
        self._deduplicated: dict[str, Job] = {}
        self._done_count = 0
        self._lock = Lock()

    def counts_by_state(self):
        with self._lock:
            return {"pending": len(self._pending), "running": len(self._inflight),
                    "done": self._done_count, "failed": len(self._failed) + len(self._quarantined)}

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

    def dequeue(self, *, kind: str | None = None, require_execution: bool = False) -> Job | None:
        with self._lock:
            index = next((i for i, row in enumerate(self._pending)
                          if (kind is None or row.kind == kind)
                          and (not require_execution or isinstance(row.payload.get("execution_spec"), dict))), None)
            if index is None:
                return None
            self._pending.rotate(-index)
            job = self._pending.popleft()
            self._pending.rotate(index)
            job.attempts += 1
            job.lease_token = uuid4().hex
            self._inflight[job.id] = deepcopy(job)
            return deepcopy(job)

    def ack(self, job: Job) -> None:
        with self._lock:
            active = self._inflight.get(job.id)
            if active is None or active.lease_token != job.lease_token:
                raise ConflictError("Job lease expired or was reclaimed by another worker")
            self._inflight.pop(job.id)
            self._done_count += 1

    def fail(self, job: Job, error: str, *, retry: bool = True) -> None:
        with self._lock:
            active = self._inflight.get(job.id)
            if active is None or active.lease_token != job.lease_token:
                raise ConflictError("Job lease expired or was reclaimed by another worker")
            active.last_error = error
            self._inflight.pop(job.id)
            if retry and job.kind != "run.submit":
                active.lease_token = None
                self._pending.append(active)
            else:
                self._failed[active.id] = deepcopy(active)

    def quarantine_submission(self, run_id: str, reason: str) -> None:
        with self._lock:
            for job in self._pending:
                if job.kind == "run.submit" and job.payload.get("run_id") == run_id:
                    job.last_error=reason
                    self._quarantined[run_id]=deepcopy(job)
            self._pending = deque(
                job for job in self._pending
                if not (job.kind == "run.submit" and job.payload.get("run_id") == run_id)
            )
            for job_id, job in list(self._inflight.items()):
                if job.kind == "run.submit" and job.payload.get("run_id") == run_id:
                    job.last_error = reason
                    self._quarantined[run_id]=deepcopy(job)
                    self._inflight.pop(job_id, None)

    def adopt_submission(self, run_id: str) -> Job | None:
        with self._lock:
            for job in self._inflight.values():
                if job.kind=="run.submit" and job.payload.get("run_id")==run_id:
                    job.lease_token=uuid4().hex
                    return deepcopy(job)
        return None

    def reconcile_submission(self, run_id: str) -> Job | None:
        with self._lock:
            job=self._quarantined.pop(run_id,None)
            if job is None:return None
            job.lease_token=uuid4().hex
            self._inflight[job.id]=deepcopy(job)
            return deepcopy(job)

    def settle_submission(self,run_id: str) -> int:
        with self._lock:
            before=sum(1 for job in self._pending
                if job.kind=="run.submit" and job.payload.get("run_id")==run_id)
            before+=sum(1 for job in self._inflight.values()
                if job.kind=="run.submit" and job.payload.get("run_id")==run_id)
            before+=sum(1 for job in self._failed.values()
                if job.kind=="run.submit" and job.payload.get("run_id")==run_id)
            self._pending=deque(job for job in self._pending
                if not (job.kind=="run.submit" and job.payload.get("run_id")==run_id))
            for job_id,job in list(self._inflight.items()):
                if job.kind=="run.submit" and job.payload.get("run_id")==run_id:
                    self._inflight.pop(job_id,None)
            for job_id,job in list(self._failed.items()):
                if job.kind=="run.submit" and job.payload.get("run_id")==run_id:
                    self._failed.pop(job_id,None)
            if self._quarantined.pop(run_id,None) is not None:before+=1
            self._done_count+=before
            return before
