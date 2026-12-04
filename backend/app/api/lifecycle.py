from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.db import get_session
from app.schemas import JobChangeList
from app.services.job_changes import ChangeLevel, job_changes
from app.sources.types import SiteSource

router = APIRouter(prefix="/api", tags=["lifecycle"])
SessionDep = Annotated[Session, Depends(get_session)]


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@router.get("/job-changes", response_model=JobChangeList)
def changes(
    session: SessionDep,
    since: Annotated[datetime, Query(description="ISO-8601 timestamp")],
    level: ChangeLevel | None = None,
    source: SiteSource | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> JobChangeList:
    return JobChangeList.model_validate(
        job_changes(
            session,
            since=_utc(since),
            level=level,
            source=source,
            limit=limit,
        )
    )
