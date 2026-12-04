"""Closed V2 HTTP responses; legacy history uses a separate read-only view."""

from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import Field, field_serializer

from app.services.listing_budget import ListingBudget
from app.services.search_estimate import Estimate
from app.services.search_execution_models import JdCheckpoint, ListCheckpoint, RunStats
from app.services.search_models import Params, PlanModel, PlanTask, Scope, Selection, Source


class PreviewResult(PlanModel):
    selection: Selection
    plan_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    requirements_count: int = Field(ge=1)
    root_task_count: int = Field(ge=1)
    merged_count: int = Field(ge=0)
    roots: tuple[PlanTask, ...]
    estimate: Estimate
    warnings: tuple[str, ...]


class ActionPolicy(PlanModel):
    min_interval_seconds: int = Field(ge=0)
    max_per_minute: int = Field(ge=0)
    max_per_hour: int = Field(ge=0)
    term_switch_seconds: int = Field(ge=0)
    max_navigations_per_10min: int = Field(ge=0)


class FlowView(PlanModel):
    id: int
    name: Literal["search_collection"]
    site: Source
    preset: Literal["daily", "weekly"]
    scope: Scope
    local_date: str
    status: Literal["pending", "running", "waiting", "paused", "completed", "superseded", "failed"]
    execution_epoch: int = Field(ge=1)
    executor_owner_id: UUID | None
    current_task_id: int | None
    started_at: datetime | None
    ended_at: datetime | None
    pause_reason: str | None
    stats: RunStats

    @field_serializer("started_at", "ended_at")
    def local_time(self, value: datetime | None) -> str | None:
        return (
            (value.replace(tzinfo=UTC) if value.tzinfo is None else value).astimezone().isoformat()
            if value
            else None
        )


class TaskView(PlanModel):
    id: int
    flow_run_id: int
    site: Source
    kind: Literal["list", "jd"]
    term: str
    filters: Params
    status: Literal[
        "pending",
        "running",
        "waiting",
        "paused",
        "completed",
        "expanded",
        "truncated",
        "failed",
        "superseded",
    ]
    pages: int = Field(ge=0)
    jobs: int = Field(ge=0)
    new_jobs: int = Field(ge=0)
    jd_count: int = Field(ge=0)
    stop_reason: str | None
    checkpoint: ListCheckpoint | JdCheckpoint


class SelectionOption(PlanModel):
    key: str
    label: str


class SelectionOptions(PlanModel):
    cities: tuple[SelectionOption, ...]
    directions: tuple[SelectionOption, ...]
    default_cities: tuple[str, ...]
    default_directions: tuple[str, ...]


class StatusResult(PlanModel):
    execution_claim: dict[str, Any] | None = None
    detail_locked_until: datetime | None = None
    selection_options: SelectionOptions
    api_version: Literal[2] = 2
    source: Source
    automation_enabled: bool
    confirmation_required: bool
    pending_event_id: int | None
    listing_locked_until: datetime | None
    listing_budget: ListingBudget
    action_policy: ActionPolicy
    flow: FlowView | None
    tasks: tuple[TaskView, ...]

    @field_serializer("listing_locked_until")
    def local_time(self, value: datetime | None) -> str | None:
        return (
            (value.replace(tzinfo=UTC) if value.tzinfo is None else value).astimezone().isoformat()
            if value
            else None
        )
