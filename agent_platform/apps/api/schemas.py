from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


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
    preflight: bool | None = None
    task_subtype: Literal["Training", "EDA", "Processing", "Testing", "Other"] | None = None
    steps: int | None = Field(default=None, ge=1, le=10000)
    seed: int | None = Field(default=None, ge=0, le=2147483647)

class AccountRefreshCreate(Payload):
    account_ref: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class TrackingBindCreate(Payload):
    entity: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    project: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    remote_run_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


class ResumeCreate(Payload):
    additional_steps: int = Field(default=40, ge=1, le=10000)

    @field_validator("additional_steps", mode="before")
    @classmethod
    def _integral_steps(cls, value):
        # Resume progress is an exact JSON integer: a boolean is an int in Python
        # and "5" would be coerced silently, so both are refused here.
        if type(value) is not int:
            raise ValueError("additional_steps must be an integer")
        return value

class ResearchProposalRunCreate(Payload):
    confirm: Literal[True]
    # Where the approved proposal may be executed. "local" is today's behaviour; "kaggle" needs an
    # exact account whose saved custom allowance is ready, and these two fields are only selectors:
    # the runtime, device and output bounds come from that allowance, never from this body.
    provider: Literal["local", "kaggle"] = "local"
    account_ref: str | None = Field(default=None, min_length=1, max_length=128,
                                    pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    accelerator: str | None = Field(default=None, min_length=1, max_length=32)


class KaggleCustomConfigure(Payload):
    """One explicit owner action; the adapter validates and bounds every field."""

    account_ref: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    username: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    allowed_recipes: list[str] = Field(min_length=1, max_length=16)
    target_python: str | None = Field(default=None, min_length=1, max_length=32)
    # Optional: sent to the adapter only when the caller states one, so a coordinator whose adapter
    # predates the accelerator argument keeps its default instead of receiving an unknown keyword.
    accelerator: str | None = Field(default=None, min_length=1, max_length=8)
    enable: bool = False
    launch_authorized: bool = False
    # Lower bounds only: the exact ceilings are the adapter's own declared ones, so nothing here can
    # silently become an obsolete hardcoded limit that refuses a wider owner policy.
    max_runs: int = Field(default=1, ge=1)
    max_runtime_seconds: int = Field(default=900, ge=60)
    max_package_bytes: int = Field(default=1_000_000, ge=1024)
    max_input_bytes: int = Field(default=1_000_000, ge=1)
    max_output_bytes: int = Field(default=1_000_000, ge=4096)

class WorkspaceConfigUpdate(Payload):
    baseline: dict[str, Any] = Field(default_factory=dict)
    data: dict[str, Any] = Field(default_factory=dict)
    evaluation: dict[str, Any] = Field(default_factory=dict)


class NotionConfigure(Payload):
    parent_page_id: str = Field(min_length=36, max_length=36)


class NotionInitialize(Payload):
    confirm_absent: bool = False


class NotionSync(Payload):
    confirm_absent_run_id: str | None = Field(default=None, min_length=1, max_length=100)

class AskCreate(Payload):
    text: str = Field(min_length=1, max_length=16000)
    task_kind: Literal["TRAINING", "EDA", "Processing", "Testing", "Other"] = "TRAINING"
    agent_profile: str = Field(default="", max_length=120)
    runtime_kind: Literal["", "acp", "cli", "api"] = ""
    endpoint: str = Field(default="", max_length=1000)
    credential_env: str = Field(default="", max_length=128)
    budget: dict[str, Any] = Field(default_factory=dict)
    autonomy: str = Field(default="", max_length=2000)
    baseline_id: str = Field(default="", max_length=200)
    data_spec: dict[str, Any] = Field(default_factory=dict)
    evaluation: dict[str, Any] = Field(default_factory=dict)


class CommentCreate(Payload):
    body: str = Field(min_length=1, max_length=8000)


class MemberGrant(Payload):
    user_id: str = Field(min_length=1, max_length=100)
    role: Literal["member", "viewer"]


class CommandRequest(Payload):
    text: str = Field(min_length=1, max_length=16000)
    context: dict[str, Any] = Field(default_factory=dict)
