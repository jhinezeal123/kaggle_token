from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


class WorkspaceCreate(Payload):
    name: str = Field(min_length=1, max_length=160)
    slug: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=80)
    description: str = Field(default="", max_length=4000)


class ExperimentCreate(Payload):
    name: str = Field(min_length=1, max_length=160)
    objective: str = Field(min_length=1, max_length=8000)
    change_summary: str = Field(default="", max_length=8000)
    base_experiment_id: str | None = None
    dataset_version: str | None = None
    validation_scope: str = "unspecified"
    config: dict[str, Any] = Field(default_factory=dict)
    target_metrics: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    code_ref: str | None = None
    notebook_path: str | None = None


class RunCreate(Payload):
    provider: str = Field(default="local", min_length=1, max_length=40)
    account_ref: str | None = None
    accelerator: str | None = None
    notes: str = Field(default="", max_length=8000)


class CommentCreate(Payload):
    body: str = Field(min_length=1, max_length=8000)


class MemberGrant(Payload):
    user_id: str = Field(min_length=1, max_length=100)
    role: Literal["member", "viewer"]


class CommandRequest(Payload):
    text: str = Field(min_length=1, max_length=16000)
    context: dict[str, Any] = Field(default_factory=dict)
