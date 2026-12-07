from datetime import UTC, datetime, time, timedelta
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends
from sqlalchemy import distinct, func, select
from sqlalchemy.orm import Session

from app.db import get_session
from app.models.job import (
    CaptureAnomaly,
    InteractionEvent,
    Job,
    JobSnapshot,
    RawResponse,
    RiskEvent,
)
from app.schemas import (
    AutomationActivityInput,
    AutomationActivityRead,
    DetailFailureInput,
    DetailFailureRead,
    TodayActivityRead,
)
from app.services.detail_failure_cooldown import record_failure
from app.services.lifecycle import transition_job_lifecycle
from app.services.risk import cancel_permit
from app.sources.config import site_config
from app.sources.detail_ids import source_job_id_from_detail_path
from app.sources.types import SiteSource

router = APIRouter(prefix="/api/activity", tags=["activity"])
SessionDep = Annotated[Session, Depends(get_session)]


@router.post("/automation", response_model=AutomationActivityRead)
def record_automation_activity(
    request: AutomationActivityInput,
    session: SessionDep,
) -> AutomationActivityRead:
    event = InteractionEvent(
        source=request.source,
        event_type=f"list_automation_{request.action}",
        origin="auto",
        endpoint_key="search",
        page_load_id=request.page_load_id,
    )
    session.add(event)
    if request.action in {"started", "stopped"}:
        session.add(
            RiskEvent(
                source=request.source,
                kind=f"list_automation_{request.action}",
                level=0,
                origin="auto",
                classification="benign",
                detail_json={
                    "page": request.page,
                    "captured": request.captured,
                    "reason": request.reason,
                    **(
                        {
                            "diagnostic": request.diagnostic.model_dump(
                                mode="json", exclude_none=True
                            )
                        }
                        if request.diagnostic
                        else {}
                    ),
                },
                context_json=request.model_dump(
                    mode="json",
                    exclude_none=True,
                    include={
                        "flow_run_id",
                        "task_run_id",
                        "execution_epoch",
                        "task_attempt",
                        "event_seq",
                        "executor_owner_id",
                    },
                ),
            )
        )
    session.commit()
    return AutomationActivityRead(id=event.id, recorded=True)


@router.post("/detail-failure", response_model=DetailFailureRead)
def record_detail_failure(
    request: DetailFailureInput,
    session: SessionDep,
) -> DetailFailureRead:
    occurred_at = datetime.now(UTC)
    anomaly = CaptureAnomaly(
        source=request.source,
        kind=request.kind,
        url=request.path,
        detail=request.note,
        occurred_at=occurred_at,
    )
    session.add(anomaly)
    cancelled = cancel_permit(session, request.permit_id, source=request.source)
    lifecycle_status = None
    failure_count = 0
    retry_at = None
    source_job_id = source_job_id_from_detail_path(request.source, request.path)
    job = (
        session.scalar(
            select(Job).where(
                Job.source == request.source,
                Job.source_job_id == source_job_id,
            )
        )
        if source_job_id
        else None
    )
    if job is not None:
        if request.kind == "detail_not_found":
            failure_count, retry_at = record_failure(
                session,
                job,
                kind=request.kind,
                observed_at=occurred_at,
                cooldown_hours=site_config(request.source).detail_failure_cooldown_hours,
            )
        if request.kind == "job_closed" and request.lifecycle_status and request.note:
            job.job_status_desc = request.note
            transition_job_lifecycle(
                session,
                job,
                request.lifecycle_status,
                evidence="detail_page",
                note=request.note,
                occurred_at=occurred_at,
            )
            lifecycle_status = job.lifecycle_status
    session.commit()
    return DetailFailureRead(
        anomaly_id=anomaly.id,
        permit_cancelled=cancelled,
        lifecycle_status=lifecycle_status,
        failure_count=failure_count,
        retry_at=retry_at,
    )


def _today_bounds(source: SiteSource, now: datetime | None = None) -> tuple[datetime, datetime]:
    timezone = ZoneInfo(site_config(source).timezone)
    current = (now or datetime.now(UTC)).astimezone(timezone)
    start = datetime.combine(current.date(), time.min, timezone).astimezone(UTC)
    return start, start + timedelta(days=1)


@router.get("/today", response_model=TodayActivityRead)
def today_activity(source: SiteSource, session: SessionDep) -> TodayActivityRead:
    start, end = _today_bounds(source)
    list_batches = int(
        session.scalar(
            select(func.count(RawResponse.id)).where(
                RawResponse.source == source,
                RawResponse.endpoint_key == "search",
                RawResponse.received_at >= start,
                RawResponse.received_at < end,
            )
        )
        or 0
    )
    jobs_created = int(
        session.scalar(
            select(func.count(Job.id)).where(
                Job.source == source,
                Job.first_seen_at >= start,
                Job.first_seen_at < end,
            )
        )
        or 0
    )
    jobs_updated = int(
        session.scalar(
            select(func.count(distinct(JobSnapshot.job_id)))
            .join(Job, Job.id == JobSnapshot.job_id)
            .where(
                Job.source == source,
                Job.first_seen_at < start,
                JobSnapshot.captured_at >= start,
                JobSnapshot.captured_at < end,
            )
        )
        or 0
    )

    def jd_count(origin: str) -> int:
        return int(
            session.scalar(
                select(func.count(InteractionEvent.id)).where(
                    InteractionEvent.source == source,
                    InteractionEvent.event_type == "completed_jd",
                    InteractionEvent.origin == origin,
                    InteractionEvent.occurred_at >= start,
                    InteractionEvent.occurred_at < end,
                )
            )
            or 0
        )

    last_ingested_at = session.scalar(
        select(func.max(RawResponse.received_at)).where(RawResponse.source == source)
    )
    last_failure = session.scalar(
        select(CaptureAnomaly.kind)
        .where(CaptureAnomaly.source == source)
        .order_by(CaptureAnomaly.occurred_at.desc(), CaptureAnomaly.id.desc())
        .limit(1)
    )
    return TodayActivityRead(
        source=source,
        list_batches=list_batches,
        jobs_created=jobs_created,
        jobs_updated=jobs_updated,
        jd_manual=jd_count("user"),
        jd_auto=jd_count("auto"),
        last_ingested_at=last_ingested_at,
        last_failure=last_failure,
    )
