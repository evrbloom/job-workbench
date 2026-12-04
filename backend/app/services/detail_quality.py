from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.job import Annotation, Job

MIN_DETAIL_LENGTH = 20
JD_ANNOTATION_NAMESPACE = "job_hunter"
JD_ANNOTATION_KEY = "jd_extraction"


def has_usable_detail(description: str | None) -> bool:
    return bool(description and len(description.strip()) >= MIN_DETAIL_LENGTH)


def detail_quality_annotation(session: Session, job_id: int) -> Annotation | None:
    for pending in session.new:
        if (
            isinstance(pending, Annotation)
            and pending.job_id == job_id
            and pending.namespace == JD_ANNOTATION_NAMESPACE
            and pending.key == JD_ANNOTATION_KEY
        ):
            return pending
    return session.scalar(
        select(Annotation).where(
            Annotation.job_id == job_id,
            Annotation.namespace == JD_ANNOTATION_NAMESPACE,
            Annotation.key == JD_ANNOTATION_KEY,
        )
    )


def record_detail_attempt(session: Session, job: Job, observed_at: datetime) -> None:
    """Track consecutive unusable detail parses without adding a schema migration."""

    annotation = detail_quality_annotation(session, job.id)
    if has_usable_detail(job.description):
        if annotation is not None:
            was_unavailable = annotation.value_json.get("status") == "jd_unavailable"
            session.delete(annotation)
            if was_unavailable:
                job.auto_jd_excluded_at = None
        return

    previous = annotation.value_json if annotation is not None else {}
    failures = int(previous.get("consecutiveFailures", 0)) + 1
    status = "jd_unavailable" if failures >= 2 else "retry"
    if annotation is None:
        annotation = Annotation(
            job_id=job.id,
            namespace=JD_ANNOTATION_NAMESPACE,
            key=JD_ANNOTATION_KEY,
        )
        session.add(annotation)
    annotation.value_json = {
        "status": status,
        "reason": "detail_too_short",
        "consecutiveFailures": failures,
        "observedLength": len((job.description or "").strip()),
        "lastAttemptAt": observed_at.isoformat(),
    }
    annotation.updated_at = observed_at
    if status == "jd_unavailable":
        job.auto_jd_excluded_at = observed_at
