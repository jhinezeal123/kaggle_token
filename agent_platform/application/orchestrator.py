from dataclasses import dataclass

from agent_platform.application.contracts import UserRequest
from agent_platform.application.experiment_service import ExperimentService
from agent_platform.application.run_service import RunService
from agent_platform.ports.agents import CodeAgent, CoordinatorAgent


@dataclass(slots=True)
class OrchestrationResult:
    experiment_id: str
    run_id: str
    plan_summary: str


class AgentOrchestrator:
    """Structured plans in; durable Experiment and Run records out."""

    def __init__(self, coordinator: CoordinatorAgent, coder: CodeAgent, experiments: ExperimentService, runs: RunService) -> None:
        self._coordinator = coordinator
        self._coder = coder
        self._experiments = experiments
        self._runs = runs

    def handle(self, request: UserRequest) -> OrchestrationResult:
        plan = self._coordinator.plan(request)
        experiment = self._experiments.create(
            workspace_id=request.workspace_id,
            name=plan.name,
            objective=plan.objective,
            actor_id=request.actor_id,
            change_summary=plan.change_summary,
            base_experiment_id=plan.baseline_experiment_id,
            dataset_version=plan.dataset_version,
            validation_scope=plan.validation_scope,
            config=plan.config,
            target_metrics=plan.target_metrics,
            tags=plan.tags,
        )
        prepared = self._coder.prepare(experiment, plan)
        experiment = self._experiments.attach_code(
            experiment.id,
            code_ref=prepared.code_ref,
            notebook_path=prepared.notebook_path or plan.notebook_folder,
            notes=prepared.notes,
            actor_id=request.actor_id,
        )
        run = self._runs.launch(
            experiment.id,
            provider=plan.provider,
            account_ref=plan.account_ref,
            accelerator=plan.accelerator,
            actor_id=request.actor_id,
        )
        return OrchestrationResult(
            experiment_id=experiment.id,
            run_id=run.id,
            plan_summary=plan.change_summary,
        )
