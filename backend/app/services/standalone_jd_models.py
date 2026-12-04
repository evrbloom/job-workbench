"""Standalone ownership protocol; never encodes a synthetic Flow/Task."""

from typing import Literal
from uuid import UUID

from pydantic import Field

from app.schemas import StandaloneExecution
from app.services.search_models import PlanModel
from app.sources.types import StandaloneSource


class StartExecution(PlanModel):
    source: StandaloneSource
    session_id: UUID
    executor_owner_id: UUID
    candidate_policy: Literal["site_standalone_v2"] = "site_standalone_v2"
    expected_current_run_id: int | None = Field(default=None, ge=1)
    expected_current_epoch: int | None = Field(default=None, ge=1, strict=True)


class ExecutionCommand(PlanModel):
    standalone_execution: StandaloneExecution


class WaitExecution(ExecutionCommand):
    reason: Literal[
        "daily_cap", "total_cap", "hourly_cap", "min_interval", "hidden", "user_takeover"
    ]
    retry_at: str | None = None


class RevokeExecution(ExecutionCommand):
    reason: Literal["user_stop", "handoff", "page_done", "risk_confirmation", "failed"]


class ReleaseExecution(RevokeExecution):
    handoff_id: UUID
    drained: Literal[True]
    captures_flushed: Literal[True]


class NavigationTarget(ExecutionCommand):
    source_job_id: str = Field(min_length=1, max_length=128)
    detail_url: str = Field(max_length=1000)
