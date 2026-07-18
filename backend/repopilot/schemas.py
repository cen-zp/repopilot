from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class RunStatus(StrEnum):
    CREATED = "created"
    QUEUED = "queued"
    PLANNING = "planning"
    AWAITING_APPROVAL = "awaiting_approval"
    REJECTED = "rejected"
    DEVELOPING = "developing"
    APPLYING = "applying"
    TESTING = "testing"
    REVIEWING = "reviewing"
    REPORTING = "reporting"
    COMPLETED = "completed"
    FAILED = "failed"


class AgentName(StrEnum):
    PLANNER = "planner"
    DEVELOPER = "developer"
    TEST = "test"
    REVIEWER = "reviewer"
    REPORTER = "reporter"


class AgentStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    WAITING = "waiting"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"


class ApprovalCheckpoint(StrEnum):
    PLAN = "plan"
    DIFF = "diff"
    REVIEWER_CONFIRMATION = "reviewer_confirmation"


class PlanStep(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=1, max_length=240)
    description: str = Field(min_length=1, max_length=2000)
    depends_on: list[str] = Field(default_factory=list)
    agent: AgentName


class PlanOutput(BaseModel):
    summary: str = Field(min_length=1, max_length=4000)
    assumptions: list[str] = Field(default_factory=list, max_length=20)
    risks: list[str] = Field(default_factory=list, max_length=20)
    ambiguities: list[str] = Field(default_factory=list, max_length=20)
    steps: list[PlanStep] = Field(min_length=1, max_length=30)


class FileChange(BaseModel):
    path: str = Field(min_length=1, max_length=300)
    content: str = Field(max_length=100_000)
    reason: str = Field(min_length=1, max_length=1000)

    @field_validator("path")
    @classmethod
    def relative_safe_path(cls, value: str) -> str:
        from pathlib import PurePosixPath

        path = PurePosixPath(value)
        if path.is_absolute() or ".." in path.parts or value.startswith("~"):
            raise ValueError("path must remain inside the sample repository")
        return value


class DeveloperOutput(BaseModel):
    summary: str = Field(min_length=1, max_length=4000)
    changes: list[FileChange] = Field(min_length=1, max_length=20)
    suggested_test_command: list[str] = Field(default_factory=lambda: ["pytest", "-q"])

    @field_validator("suggested_test_command")
    @classmethod
    def normalize_known_safe_pytest_argv(cls, value: list[str]) -> list[str]:
        # Some compatible APIs serialize the example as one string. Normalize
        # only this exact safe representation; all other commands still reach
        # the executor unchanged and are rejected unless explicitly allowlisted.
        if value == ["pytest -q"]:
            return ["pytest", "-q"]
        return value


class ReviewerOutput(BaseModel):
    verdict: Literal["approved", "changes_requested", "human_confirmation"]
    summary: str = Field(min_length=1, max_length=4000)
    requirement_coverage: float = Field(ge=0, le=1)
    blocking_issues: list[str] = Field(default_factory=list, max_length=30)
    security_findings: list[str] = Field(default_factory=list, max_length=30)


class ReporterOutput(BaseModel):
    title: str = Field(min_length=1, max_length=240)
    summary: str = Field(min_length=1, max_length=8000)
    changed_files: list[str] = Field(default_factory=list)
    test_summary: str = Field(max_length=4000)
    risks: list[str] = Field(default_factory=list)
    final_conclusion: str = Field(min_length=1, max_length=4000)


class ProviderResult(BaseModel):
    data: Any
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    simulated: bool = False
    model: str


class CreateRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requirement: str = Field(min_length=5, max_length=12_000)
    acceptance_criteria: list[str] = Field(default_factory=list, max_length=30)
    repository: str = Field(
        default="sample_repo", pattern=r"^[a-z][a-z0-9_-]{0,63}$"
    )


class RepositoryView(BaseModel):
    id: str
    backend: Literal["copy", "git_worktree"]
    pinned_commit: str | None = None
    capabilities: list[
        Literal["isolated_copy", "pinned_worktree", "container_test"]
    ]


class ApprovalRequest(BaseModel):
    checkpoint: ApprovalCheckpoint
    note: str | None = Field(default=None, max_length=2000)


class RetryRequest(BaseModel):
    from_node: Literal["planner", "developer", "test", "reviewer", "reporter"] | None = None


class EventView(BaseModel):
    id: int
    sequence: int
    event_type: str
    node: str | None
    message: str
    payload: dict[str, Any]
    created_at: datetime
    attempt_id: str | None = None


class ArtifactView(BaseModel):
    id: int
    kind: str
    name: str
    content: Any
    created_at: datetime
    attempt_id: str | None = None
    node: str | None = None
    revision: int = 1
    content_sha256: str | None = None


class AgentView(BaseModel):
    name: AgentName
    status: AgentStatus
    attempt: int
    started_at: datetime | None
    finished_at: datetime | None
    error: str | None


class StatsView(BaseModel):
    duration_ms: int
    model_calls: int
    input_tokens: int
    output_tokens: int
    simulated_calls: int
    iterations: int


class ExecutionView(BaseModel):
    state: Literal["queued", "leased", "running", "backoff", "idle"] = "idle"
    attempt_id: str | None = None
    node: str | None = None
    lease_expires_at: datetime | None = None
    resumed: bool = False


class AttemptView(BaseModel):
    id: str
    node: str
    attempt_no: int
    trigger: str
    status: str
    checkpoint_before: str | None = None
    checkpoint_after: str | None = None
    provider_mode: str
    model: str
    prompt_version: str
    schema_version: str
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error: str | None = None


class ApprovalView(BaseModel):
    id: int
    checkpoint: ApprovalCheckpoint
    artifact_id: int | None = None
    artifact_sha256: str | None = None
    decision: Literal["approved", "rejected"]
    note: str | None = None
    decided_at: datetime


class RunSummary(BaseModel):
    id: str
    status: RunStatus
    requirement: str
    repository: str
    provider_mode: str
    current_node: str | None
    failed_node: str | None
    error: str | None
    created_at: datetime
    updated_at: datetime


class RunDetail(RunSummary):
    model_config = ConfigDict(from_attributes=True)

    acceptance_criteria: list[str]
    approval_note: str | None
    approval_checkpoint: ApprovalCheckpoint | None = None
    checkpoint: str | None = None
    version: int = 0
    approved_patch_artifact_id: int | None = None
    agents: list[AgentView]
    events: list[EventView]
    artifacts: list[ArtifactView]
    attempts: list[AttemptView] = Field(default_factory=list)
    approvals: list[ApprovalView] = Field(default_factory=list)
    execution: ExecutionView = Field(default_factory=ExecutionView)
    stats: StatsView


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    provider_mode: str
    model: str
    prompt_version: str
    schema_version: str


class EvaluationTaskResult(BaseModel):
    name: str
    run_id: str
    workflow_status: RunStatus
    test_passed: bool
    reviewer_verdict: str | None
    requirement_coverage: float
    preset_defect_expected: bool
    preset_defect_detected: bool
    duration_ms: int
    model_calls: int
    input_tokens: int
    output_tokens: int


class EvaluationReport(BaseModel):
    id: str
    provider_mode: str
    simulated: bool
    created_at: datetime
    task_count: int
    workflow_success_rate: float
    test_pass_rate: float
    average_requirement_coverage: float
    reviewer_defect_detection_rate: float
    average_duration_ms: float
    total_model_calls: int
    total_input_tokens: int
    total_output_tokens: int
    tasks: list[EvaluationTaskResult]
    limitations: list[str]
