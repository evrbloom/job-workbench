from __future__ import annotations

from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.job import CaptureAnomaly, Job
from app.services.lifecycle import transition_job_lifecycle

CLOSED_NOTE = "职位已关闭"


def apply_pending_detail_lifecycle(session: Session, job: Job) -> bool:
    """Apply a close report that arrived before its detail-only job row."""

    if not job.canonical_url:
        return False
    path = urlsplit(job.canonical_url).path
    anomaly = session.scalar(
        select(CaptureAnomaly)
        .where(
            CaptureAnomaly.source == "boss",
            CaptureAnomaly.kind == "job_closed",
            CaptureAnomaly.url == path,
            CaptureAnomaly.detail == CLOSED_NOTE,
        )
        .order_by(CaptureAnomaly.occurred_at.desc(), CaptureAnomaly.id.desc())
        .limit(1)
    )
    if anomaly is None:
        return False
    job.job_status_desc = CLOSED_NOTE
    return transition_job_lifecycle(
        session,
        job,
        "closed",
        evidence="detail_page",
        note=CLOSED_NOTE,
        occurred_at=anomaly.occurred_at,
    )
