from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.job import Job, JobRefreshEvent
from app.sources.types import SiteSource

# These fields describe when/how an observation was recorded, not a change in
# the vacancy itself. rule_version is record-only when the derived rule output
# (flags/evidence) did not change; those output fields remain substantive.
RECORD_ONLY_SNAPSHOT_FIELDS = frozenset(
    {
        "capture_method",
        "detail_fetched_at",
        "parser_version",
        "posted_at",
        "rule_version",
    }
)


def substantive_snapshot_fields(changed_fields: list[str]) -> list[str]:
    return sorted(set(changed_fields) - RECORD_ONLY_SNAPSHOT_FIELDS)


def record_refresh_event(
    session: Session,
    *,
    job: Job,
    source: SiteSource,
    observed_at: datetime,
    posted_at: datetime,
) -> bool:
    exists = session.scalar(
        select(JobRefreshEvent.id).where(
            JobRefreshEvent.job_id == job.id,
            JobRefreshEvent.observed_at == observed_at,
            JobRefreshEvent.posted_at == posted_at,
        )
    )
    if exists is not None:
        return False
    session.add(
        JobRefreshEvent(
            job_id=job.id,
            observed_at=observed_at,
            posted_at=posted_at,
            source=source,
        )
    )
    return True
