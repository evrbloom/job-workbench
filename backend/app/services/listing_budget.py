"""Site/local-day passive response budget. GET projections only SELECT indexed raw metadata."""

from datetime import UTC, datetime, time, timedelta
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.job import FlowRun, RawResponse
from app.schemas import ListingBudget
from app.services.search_execution_models import ExecutionConflict, ListCheckpoint
from app.services.search_models import PlanModel
from app.sources.config import site_config


class ListingAdmission(PlanModel):
    execution_epoch: int = Field(ge=1, strict=True)
    executor_owner_id: UUID
    task_run_id: int = Field(ge=1, strict=True)
    attempt: int = Field(ge=1, strict=True)
    page_load_id: str | None = Field(default=None, min_length=8, max_length=128)
    action_kind: Literal["navigate", "scroll", "click"]


def project_listing_budget(
    session: Session, source: str, now: datetime | None = None
) -> ListingBudget:
    config = site_config(source)
    instant = now or datetime.now(UTC)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=UTC)
    local = instant.astimezone(ZoneInfo(config.timezone))
    start = datetime.combine(local.date(), time.min, local.tzinfo)
    end = datetime.combine(local.date() + timedelta(days=1), time.min, local.tzinfo)
    cap = config.listing_daily_batch_cap
    used = 0
    if cap:
        used = int(
            session.scalar(
                select(func.count())
                .select_from(RawResponse)
                .where(
                    RawResponse.source == source,
                    RawResponse.url_path.in_(config.search_response_paths),
                    RawResponse.received_at >= start.astimezone(UTC),
                    RawResponse.received_at < end.astimezone(UTC),
                )
            )
            or 0
        )
    return ListingBudget(
        local_date=local.date().isoformat(),
        cap=cap,
        used=used,
        remaining=max(0, cap - used) if cap else None,
        exhausted=bool(cap and used >= cap),
        resets_at=end.astimezone().isoformat(),
    )


def pause_for_listing_cap(session: Session, source: str, now: datetime | None = None) -> bool:
    from app.services.search_execution import current_run, is_v2, pause_run

    budget = project_listing_budget(session, source, now)
    if not budget.exhausted:
        return False
    flow = current_run(session, source, open_only=True)
    if is_v2(flow) and flow.status in {"running", "waiting", "pending"}:
        # Risk has priority even if this same response consumes the last batch.
        from app.services.risk import project_risk_state

        state = project_risk_state(session, source, now)
        reason = "risk_confirmation" if state.confirmation_required else "listing_daily_cap"
        pause_run(session, flow, reason, now or datetime.now(UTC))
    return True


def listing_admission(
    session: Session, flow: FlowRun, request: ListingAdmission
) -> tuple[bool, str | None]:
    from app.services.risk import project_risk_state
    from app.services.search_execution import execution_task, pause_run

    task = execution_task(
        session,
        flow,
        request.task_run_id,
        request.execution_epoch,
        str(request.executor_owner_id),
        request.attempt,
    )
    if task.kind != "list":
        raise ExecutionConflict("listing admission requires a list task")
    cp = ListCheckpoint.model_validate(task.checkpoint_json)
    if request.action_kind != "navigate" and (
        request.page_load_id is None or cp.progress.page_load_id not in {None, request.page_load_id}
    ):
        raise ExecutionConflict("pageLoadId does not match current attempt")
    if request.action_kind == "navigate" and request.page_load_id not in {
        None,
        cp.progress.page_load_id,
    }:
        raise ExecutionConflict("pageLoadId does not match current attempt")
    if request.action_kind != "navigate" and cp.progress.page_load_id is None:
        task.checkpoint_json = cp.model_copy(
            update={
                "progress": cp.progress.model_copy(update={"page_load_id": request.page_load_id})
            }
        ).model_dump(mode="json")
    state = project_risk_state(session, flow.site)
    reason = (
        "risk_confirmation"
        if state.confirmation_required
        else "risk_locked"
        if state.listing_locked_until
        else None
    )
    if reason:
        pause_run(session, flow, "risk_confirmation", datetime.now(UTC))
        return False, reason
    if pause_for_listing_cap(session, flow.site):
        return False, "listing_daily_cap"
    if not site_config(flow.site).automation_enabled:
        raise ExecutionConflict("automation disabled")
    return True, None
