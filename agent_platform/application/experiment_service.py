from contextlib import nullcontext
from agent_platform.application.errors import ConflictError, NotFoundError
from agent_platform.domain.entities import Experiment
from agent_platform.domain.enums import ExperimentStatus
from agent_platform.domain.events import DomainEvent
from agent_platform.ports.events import EventPublisher
from agent_platform.ports.repositories import ExperimentRepository
from agent_platform.ports.transactions import UnitOfWork


class ExperimentService:
    def __init__(self, repo: ExperimentRepository, events: EventPublisher, uow: UnitOfWork | None = None) -> None:
        self._repo = repo
        self._events = events
        self._transaction = uow.transaction if uow else nullcontext

    def create(
        self,
        *,
        workspace_id: str,
        name: str,
        objective: str,
        actor_id: str,
        change_summary: str = "",
        base_experiment_id: str | None = None,
        dataset_version: str | None = None,
        validation_scope: str = "unspecified",
        config: dict | None = None,
        target_metrics: list[str] | None = None,
        tags: list[str] | None = None,
    ) -> Experiment:
        experiment = Experiment(
            workspace_id=workspace_id,
            name=name,
            objective=objective,
            created_by=actor_id,
            change_summary=change_summary,
            base_experiment_id=base_experiment_id,
            dataset_version=dataset_version,
            validation_scope=validation_scope,
            config=dict(config or {}),
            target_metrics=list(target_metrics or []),
            tags=list(tags or []),
        )
        with self._transaction():
            self._repo.save(experiment)
            self._emit(experiment, "experiment.created", actor_id)
        return experiment

    def attach_code(
        self,
        experiment_id: str,
        *,
        code_ref: str | None,
        notebook_path: str | None,
        notes: str = "",
        actor_id: str | None = None,
    ) -> Experiment:
        with self._transaction():
            experiment = self.require(experiment_id)
            if experiment.frozen:
                raise ConflictError("Launched experiment is immutable; create a new variant")
            experiment.code_ref = code_ref
            experiment.notebook_path = notebook_path
            if notes:
                experiment.notes = (experiment.notes + "\n" + notes).strip()
            experiment.mark_ready()
            self._repo.save(experiment)
            self._emit(experiment, "experiment.code_prepared", actor_id)
        return experiment

    def mark_active(self, experiment_id: str, actor_id: str | None = None, *, expected_version: int | None = None) -> Experiment:
        with self._transaction():
            experiment = self.require(experiment_id)
            if expected_version is not None and experiment.version != expected_version:
                raise ConflictError("Experiment changed while launching; reload its specification before retrying")
            if not experiment.frozen:
                experiment.frozen = True
                experiment.status = ExperimentStatus.ACTIVE
                self._repo.save(experiment)
                self._emit(experiment, "experiment.activated", actor_id)
        return experiment

    def require(self, experiment_id: str) -> Experiment:
        experiment = self._repo.get(experiment_id)
        if experiment is None:
            raise NotFoundError(f"experiment not found: {experiment_id}")
        return experiment

    def list(self, workspace_id: str, *, limit: int = 100):
        return self._repo.list(workspace_id, limit=limit)

    def _emit(self, experiment: Experiment, event_type: str, actor_id: str | None) -> None:
        self._events.publish(DomainEvent(
            workspace_id=experiment.workspace_id,
            event_type=event_type,
            aggregate_type="experiment",
            aggregate_id=experiment.id,
            actor_id=actor_id,
            payload={"name": experiment.name, "status": experiment.status.value},
        ))
