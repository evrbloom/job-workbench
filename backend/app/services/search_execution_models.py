"""Closed V2 command, checkpoint and runtime payloads (no client-written facts)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.services.search_models import PlanModel, PlanSnapshot, PlanTask, Selection

Coverage = Literal["complete", "partial", "unproven"]
PauseReason = Literal[
    "user_pause", "risk_confirmation", "login_expired", "environment_lost", "listing_daily_cap"
]


class StartRequest(Selection):
    request_id: UUID
    plan_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_current_run_id: int | None = Field(ge=1)
    executor_owner_id: UUID


class PauseRequest(PlanModel):
    expected_epoch: int = Field(ge=1, strict=True)
    reason: PauseReason = "user_pause"


class ResumeRequest(PlanModel):
    expected_epoch: int = Field(ge=1, strict=True)
    executor_owner_id: UUID


class TaskEvent(PlanModel):
    executor_owner_id: UUID
    execution_epoch: int = Field(ge=1, strict=True)
    attempt: int = Field(ge=1, strict=True)
    page_load_id: str = Field(min_length=8, max_length=128)
    event_seq: int = Field(ge=0, strict=True)
    event: Literal["progress", "natural_end", "depth_reached", "failed", "waiting"]
    reason: str | None = Field(default=None, max_length=64)


class Progress(PlanModel):
    attempt: int = Field(default=0, ge=0, strict=True)
    search_run_id: int | None = Field(default=None, ge=1)
    page_load_id: str | None = Field(default=None, min_length=8, max_length=128)
    last_event_seq: int = Field(default=-1, ge=-1, strict=True)
    valid_prefix_items: int = Field(default=0, ge=0, strict=True)
    valid_prefix_pages: int = Field(default=0, ge=0, strict=True)
    observed_unique_jobs: int = Field(default=0, ge=0, strict=True)
    platform_total: int | None = Field(default=None, ge=0, strict=True)
    filter_applied: bool | None = None
    stop_reason: str | None = Field(default=None, max_length=64)


class Issue(PlanModel):
    task_id: int | None
    code: Literal[
        "platform_cap",
        "cap_suspected",
        "filter_mismatch",
        "failed",
        "unknown_total",
        "partition_unproven",
        "interrupted",
        "natural_end_unproven",
    ]


class ListCheckpoint(PlanModel):
    schema_version: Literal[2] = 2
    plan: PlanTask
    parent_task_id: int | None = Field(default=None, ge=1)
    progress: Progress = Field(default_factory=Progress)
    coverage: Coverage = "unproven"
    issues: tuple[Issue, ...] = ()
    retry_count: int = Field(default=0, ge=0, strict=True)
    activation_count: int = Field(default=0, ge=0, strict=True)
    activation_progress: tuple[int, int, int] = (0, 0, 0)


class JdProgress(PlanModel):
    completed: int = Field(default=0, ge=0, strict=True)
    pending: int = Field(default=0, ge=0, strict=True)
    resume_at: datetime | None = None


class JdCheckpoint(PlanModel):
    schema_version: Literal[2] = 2
    kind: Literal["jd"] = "jd"
    policy: Literal["recent_only", "recent_with_site_backlog"]
    activation_count: int = Field(default=0, ge=0, strict=True)
    activation_progress: tuple[int, int, int] = (0, 0, 0)
    progress: JdProgress = Field(default_factory=JdProgress)


class JdCounts(PlanModel):
    observed: int = Field(default=0, ge=0, strict=True)
    existing: int = Field(default=0, ge=0, strict=True)
    missing: int = Field(default=0, ge=0, strict=True)
    pending: int = Field(default=0, ge=0, strict=True)
    unknown_reason: int = Field(default=0, ge=0, strict=True)
    carry_pending: int = Field(default=0, ge=0, strict=True)
    as_of: datetime

    @model_validator(mode="after")
    def consistent(self) -> JdCounts:
        if self.observed != self.existing + self.missing or self.pending > self.missing:
            raise ValueError("inconsistent JD counts")
        return self


class Safety(PlanModel):
    listing_interval_seconds: int = Field(ge=0, strict=True)
    listing_clean_pages: int = Field(ge=0, strict=True)
    listing_rate_changed_at: datetime
    listing_risk_floor_seconds: int = Field(ge=0, strict=True)
    listing_risk_memory_until: datetime | None = None


class Metrics(PlanModel):
    list_state: Literal["pending", "running", "paused", "ended"] = "pending"
    regular_satisfied: bool | None
    coverage: Coverage = "unproven"
    issues: tuple[Issue, ...] = ()
    jd: JdCounts
    safety: Safety


class RunStats(PlanModel):
    schema_version: Literal[2] = 2
    snapshot: PlanSnapshot
    metrics: Metrics
    settlements: dict[str, datetime] = Field(default_factory=dict)


class ExecutionConflict(ValueError):
    """Stale command or missing execution evidence; no partial state is committed."""
