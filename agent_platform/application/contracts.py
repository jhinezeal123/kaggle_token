from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class UserRequest:
    workspace_id: str
    actor_id: str
    text: str
    context: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ExperimentPlan:
    name: str
    objective: str
    change_summary: str
    provider: str
    account_ref: str | None = None
    accelerator: str | None = None
    baseline_experiment_id: str | None = None
    notebook_folder: str | None = None
    dataset_version: str | None = None
    validation_scope: str = "unspecified"
    config: dict[str, Any] = field(default_factory=dict)
    target_metrics: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)


@dataclass(slots=True)
class CodePreparationResult:
    code_ref: str | None
    notebook_path: str | None
    notes: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class AnalysisResult:
    summary: str
    metrics: dict[str, float] = field(default_factory=dict)
    recommendations: list[str] = field(default_factory=list)
