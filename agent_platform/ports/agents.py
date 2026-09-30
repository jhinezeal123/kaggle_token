from typing import Protocol

from agent_platform.application.contracts import AnalysisResult, CodePreparationResult, ExperimentPlan, UserRequest
from agent_platform.domain.entities import Experiment, Run


class CoordinatorAgent(Protocol):
    def plan(self, request: UserRequest) -> ExperimentPlan: ...


class CodeAgent(Protocol):
    def prepare(self, experiment: Experiment, plan: ExperimentPlan) -> CodePreparationResult: ...


class AnalysisAgent(Protocol):
    def analyze(self, experiment: Experiment, run: Run) -> AnalysisResult: ...
