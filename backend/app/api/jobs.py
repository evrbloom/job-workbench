from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.db import get_session
from app.models.job import Job
from app.schemas import (
    DetailStatusRequest,
    DetailStatusResult,
    JdPendingItem,
    JdPendingResult,
    JobBatchRequest,
    JobBatchResult,
    JobList,
    JobRead,
    PageJobRead,
    PageJobsResult,
)
from app.services.job_service import (
    JobIdentityConflict,
    detail_status,
    jd_pending,
    list_jobs,
    page_jobs,
    upsert_jobs,
)
from app.sources.types import DEFAULT_SOURCE, SiteSource

router = APIRouter(prefix="/api/jobs", tags=["jobs"])
SessionDep = Annotated[Session, Depends(get_session)]


@router.post("/batch", response_model=JobBatchResult)
def batch_upsert(request: JobBatchRequest, session: SessionDep) -> JobBatchResult:
    try:
        return upsert_jobs(session, request.jobs)
    except JobIdentityConflict as exc:
        raise HTTPException(status_code=409, detail=exc.detail) from exc


@router.post("/detail-status", response_model=DetailStatusResult)
def job_detail_status(request: DetailStatusRequest, session: SessionDep) -> DetailStatusResult:
    missing, present, flags = detail_status(session, request.source, request.job_ids)
    return DetailStatusResult(missing=missing, present=present, flags=flags)


@router.get("/page", response_model=PageJobsResult)
def jobs_for_page(
    session: SessionDep,
    source: SiteSource,
    page_load_id: Annotated[str, Query(min_length=8, max_length=128)],
) -> PageJobsResult:
    term, items = page_jobs(session, source, page_load_id)
    return PageJobsResult(
        source=source,
        page_load_id=page_load_id,
        term=term,
        items=[PageJobRead.model_validate(item) for item in items],
    )


@router.get("/jd-pending", response_model=JdPendingResult)
def pending_jd(
    session: SessionDep,
    source: SiteSource = DEFAULT_SOURCE,
    terms: Annotated[list[str] | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    preferred_only: bool = False,
    include_unrelated: bool = False,
    exclude: Annotated[list[str] | None, Query(max_length=1000)] = None,
    flow_id: Annotated[int | None, Query(ge=1)] = None,
    include_unavailable: bool = False,
    eligible_only: bool = False,
    boss_eligible_only: Annotated[bool | None, Query(deprecated=True)] = None,
) -> JdPendingResult:
    try:
        (
            items,
            total,
            pending,
            related_pending,
            daily_pending,
            backlog_pending,
            unavailable,
            with_jd,
            selected,
        ) = jd_pending(
            session,
            source,
            terms,
            limit,
            preferred_only=preferred_only,
            include_unrelated=include_unrelated,
            exclude=exclude,
            flow_id=flow_id,
            include_unavailable=include_unavailable,
            eligible_only=eligible_only or bool(boss_eligible_only),
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return JdPendingResult(
        source=source,
        terms=selected,
        total=total,
        pending=pending,
        related_pending=related_pending,
        daily_pending=daily_pending,
        backlog_pending=backlog_pending,
        unavailable=unavailable,
        with_jd=with_jd,
        items=[JdPendingItem.model_validate(item) for item in items],
    )


@router.get("", response_model=JobList)
def get_jobs(
    session: SessionDep,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    q: Annotated[str | None, Query(max_length=100)] = None,
    lifecycle: Annotated[str | None, Query(pattern="^(active|suspected_closed|closed)$")] = None,
    first_seen_week: Annotated[str | None, Query(pattern=r"^\d{4}-\d{2}-\d{2}$")] = None,
) -> JobList:
    items, total = list_jobs(
        session,
        offset=offset,
        limit=limit,
        query=q,
        lifecycle=lifecycle,
        first_seen_week=first_seen_week,
    )
    return JobList(
        items=[JobRead.model_validate(job) for job in items],
        total=total,
        offset=offset,
        limit=limit,
    )


@router.get("/{job_id}", response_model=JobRead)
def get_job(job_id: int, session: SessionDep) -> JobRead:
    job = session.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return JobRead.model_validate(job)
