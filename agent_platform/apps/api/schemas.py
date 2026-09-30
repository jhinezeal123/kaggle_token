from typing import Any

from pydantic import BaseModel, Field


class WorkspaceCreate(BaseModel):
    name: str
    slug: str
    actor_id: str
    description: str = ""


class ExperimentCreate(BaseModel):
    workspace_id: str
    name: str
    objective: str
    actor_id: str
    change_summary: str = ""
    base_experiment_id: str | None = None
    dataset_version: str | None = None
    validation_scope: str = "unspecified"
    config: dict[str, Any] = Field(default_factory=dict)
    target_metrics: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    code_ref: str | None = None
    notebook_path: str | None = None


class RunCreate(BaseModel):
    actor_id: str
    provider: str = "kaggle"
    account_ref: str | None = None
    accelerator: str | None = None
    notes: str = ""


class CancelRequest(BaseModel):
    actor_id: str


class HeartbeatRequest(BaseModel):
    actor_id: str | None = None
    progress: float | None = Field(default=None, ge=0.0, le=1.0)
    eta_seconds: int | None = Field(default=None, ge=0)
    metrics: dict[str, float] = Field(default_factory=dict)
    primary_metric: str | None = None
    notes: str | None = None


class CommentCreate(BaseModel):
    author_id: str
    body: str


class CommandRequest(BaseModel):
    workspace_id: str
    actor_id: str
    text: str
    context: dict[str, Any] = Field(default_factory=dict)
