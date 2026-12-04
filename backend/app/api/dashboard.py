from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, PlainTextResponse
from sqlalchemy.orm import Session

from app.db import get_session
from app.schemas import ApiModel
from app.services.daily_summary import daily_summary
from app.services.dashboard import (
    dashboard_progress,
    descriptive_analytics,
    jobs_csv,
    lifecycle_dashboard,
    query_current_jobs,
)
from app.services.maintenance import maintenance_summary
from app.services.scope import scope_service
from app.services.search_plan import PRIORITIES
from app.sources.types import SiteSource

router = APIRouter(tags=["dashboard"])
SessionDep = Annotated[Session, Depends(get_session)]
STATIC_DIR = Path(__file__).resolve().parents[1] / "static"


class DailyCategoryCounts(ApiModel):
    class_1: int
    class_2: int


class DailyActiveCategory(ApiModel):
    total: int
    with_jd: int
    missing_jd: int


class DailyActiveCounts(ApiModel):
    class_1: DailyActiveCategory
    class_2: DailyActiveCategory


class DailyMovementCounts(ApiModel):
    new: DailyCategoryCounts
    closed: DailyCategoryCounts
    net_change: DailyCategoryCounts


class RemoteMovementCounts(ApiModel):
    new: int
    closed: int
    net_change: int


class RemoteSummary(RemoteMovementCounts):
    day_over_day: RemoteMovementCounts
    current_active: DailyActiveCategory


class DailyMovement(DailyMovementCounts):
    source: str


class DailySiteSummary(DailyMovement):
    day_over_day: DailyMovementCounts
    current_active: DailyActiveCounts
    remote_backup: RemoteSummary


class DailyTrendDay(ApiModel):
    date: date
    sites: list[DailyMovement]
    total: DailyMovement


class DailyCollectionStatus(ApiModel):
    source: str
    status: str
    completed: bool
    list_completed: bool
    covered_terms: int
    planned_terms: int
    remote_covered_terms: int
    remote_planned_terms: int


class DailySummaryRead(ApiModel):
    date: date
    sites: list[DailySiteSummary]
    total: DailySiteSummary
    trend: list[DailyTrendDay]
    collection: list[DailyCollectionStatus]
    methodology: list[str]


class JobMaintenanceRead(ApiModel):
    generated_at: datetime
    database_bytes: int
    raw_responses: int
    job_snapshots: int
    lifecycle: list[dict]
    suspected_pending: int
    closed_reappeared: dict
    latest_backup: dict | None
    stale_preview: dict


@router.get("/dashboard", include_in_schema=False)
def dashboard_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "dashboard.html", media_type="text/html")


@router.get("/api/dashboard/progress")
def progress(
    session: SessionDep,
    period: Literal["day", "week", "month"] = "day",
    anchor: date | None = None,
    priority: Annotated[str | None, Query()] = None,
) -> dict:
    return dashboard_progress(
        session,
        period=period,
        anchor=anchor or datetime.now().astimezone().date(),
        priority=priority if priority in PRIORITIES else None,
    )


@router.get("/api/daily-summary", response_model=DailySummaryRead)
def get_daily_summary(
    session: SessionDep,
    selected_date: Annotated[date | None, Query(alias="date")] = None,
) -> DailySummaryRead:
    result = daily_summary(
        session,
        selected_date or datetime.now().astimezone().date(),
    )
    return DailySummaryRead.model_validate(result)


@router.get("/api/job-maintenance", response_model=JobMaintenanceRead)
def get_job_maintenance(session: SessionDep) -> JobMaintenanceRead:
    return JobMaintenanceRead.model_validate(maintenance_summary(session))


def _job_query(
    session: Session,
    *,
    view: Literal["all", "plan"],
    days: int,
    page: int,
    limit: int,
    q: str | None,
    source: SiteSource | None,
    priority: str | None,
    has_jd: bool | None,
    outsourcing: str | None,
    new_this_week: bool,
    location: str | None,
    experience_min: int | None,
    experience_max: int | None,
    salary_min: float | None,
    salary_max: float | None,
    band: str | None,
) -> dict:
    if location is not None and not scope_service.valid_location_key(location):
        raise HTTPException(status_code=422, detail=f"unknown location filter: {location}")
    return query_current_jobs(
        session,
        view=view,
        days=days,
        page=page,
        limit=limit,
        q=q,
        source=source,
        priority=priority,
        has_jd=has_jd,
        outsourcing=outsourcing,
        new_this_week=new_this_week,
        location=location,
        experience_min=experience_min,
        experience_max=experience_max,
        salary_min=salary_min,
        salary_max=salary_max,
        band=band,
    )


@router.get("/api/dashboard/jobs")
def dashboard_jobs(
    session: SessionDep,
    view: Literal["all", "plan"] = "plan",
    days: Annotated[int, Query(ge=1, le=180)] = 14,
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1, le=50)] = 50,
    q: Annotated[str | None, Query(max_length=100)] = None,
    source: SiteSource | None = None,
    priority: Annotated[str | None, Query(pattern="^(p0|p1|p2|p3|spare)$")] = None,
    has_jd: Annotated[bool | None, Query(alias="hasJd")] = None,
    outsourcing: Annotated[str | None, Query(pattern="^(none|confirmed|suspected)$")] = None,
    new_this_week: bool = False,
    location: Annotated[str | None, Query(max_length=50)] = None,
    experience_min: Annotated[int | None, Query(alias="experienceMin", ge=0, le=50)] = None,
    experience_max: Annotated[int | None, Query(alias="experienceMax", ge=0, le=50)] = None,
    salary_min: Annotated[float | None, Query(alias="salaryMin", ge=0)] = None,
    salary_max: Annotated[float | None, Query(alias="salaryMax", ge=0)] = None,
    band: Annotated[str | None, Query(pattern="^(H|M|boundary|L|excluded)$")] = None,
) -> dict:
    return _job_query(
        session,
        view=view,
        days=days,
        page=page,
        limit=limit,
        q=q,
        source=source,
        priority=priority,
        has_jd=has_jd,
        outsourcing=outsourcing,
        new_this_week=new_this_week,
        location=location,
        experience_min=experience_min,
        experience_max=experience_max,
        salary_min=salary_min,
        salary_max=salary_max,
        band=band,
    )


@router.get("/api/dashboard/jobs.csv", response_class=PlainTextResponse)
def dashboard_jobs_csv(
    session: SessionDep,
    view: Literal["all", "plan"] = "plan",
    days: Annotated[int, Query(ge=1, le=180)] = 14,
    q: Annotated[str | None, Query(max_length=100)] = None,
    source: SiteSource | None = None,
    priority: Annotated[str | None, Query(pattern="^(p0|p1|p2|p3|spare)$")] = None,
    has_jd: Annotated[bool | None, Query(alias="hasJd")] = None,
    outsourcing: Annotated[str | None, Query(pattern="^(none|confirmed|suspected)$")] = None,
    new_this_week: bool = False,
    location: Annotated[str | None, Query(max_length=50)] = None,
    experience_min: Annotated[int | None, Query(alias="experienceMin", ge=0, le=50)] = None,
    experience_max: Annotated[int | None, Query(alias="experienceMax", ge=0, le=50)] = None,
    salary_min: Annotated[float | None, Query(alias="salaryMin", ge=0)] = None,
    salary_max: Annotated[float | None, Query(alias="salaryMax", ge=0)] = None,
    band: Annotated[str | None, Query(pattern="^(H|M|boundary|L|excluded)$")] = None,
) -> PlainTextResponse:
    result = _job_query(
        session,
        view=view,
        days=days,
        page=1,
        limit=100_000,
        q=q,
        source=source,
        priority=priority,
        has_jd=has_jd,
        outsourcing=outsourcing,
        new_this_week=new_this_week,
        location=location,
        experience_min=experience_min,
        experience_max=experience_max,
        salary_min=salary_min,
        salary_max=salary_max,
        band=band,
    )
    return PlainTextResponse(
        jobs_csv(result),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=job-hunter.csv"},
    )


@router.get("/api/dashboard/lifecycle")
def dashboard_lifecycle(
    session: SessionDep,
    days: Annotated[int, Query(ge=7, le=365)] = 30,
    source: SiteSource | None = None,
    priority: Annotated[str | None, Query(pattern="^(p0|p1|p2|p3|spare)$")] = None,
    status: Annotated[str | None, Query(pattern="^(paused|closed|suspected_closed)$")] = None,
) -> dict:
    return lifecycle_dashboard(session, days=days, source=source, priority=priority, status=status)


@router.get("/api/dashboard/analytics")
def dashboard_analytics(
    session: SessionDep,
    days: Annotated[int, Query(ge=1, le=180)] = 14,
) -> dict:
    return descriptive_analytics(session, days=days)
