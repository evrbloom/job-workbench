from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.job import Annotation, Job
from app.services.query_relations import ids

NAMESPACE = "job_hunter"
KEY = "jd_failure_cooldown"
LONG_COOLDOWN_FAILURES = 3
LONG_COOLDOWN_HOURS = 72


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _annotation(session: Session, job_id: int) -> Annotation | None:
    for pending in session.new:
        if (
            isinstance(pending, Annotation)
            and pending.job_id == job_id
            and pending.namespace == NAMESPACE
            and pending.key == KEY
        ):
            return pending
    return session.scalar(
        select(Annotation).where(
            Annotation.job_id == job_id,
            Annotation.namespace == NAMESPACE,
            Annotation.key == KEY,
        )
    )


def record_failure(
    session: Session,
    job: Job,
    *,
    kind: str,
    observed_at: datetime,
    cooldown_hours: int,
) -> tuple[int, datetime | None]:
    """Persist per-job retries without turning a non-risk failure into a Flow brake."""

    if cooldown_hours <= 0:
        return 0, None
    annotation = _annotation(session, job.id)
    previous = dict(annotation.value_json or {}) if annotation is not None else {}
    failure_count = int(previous.get("failureCount", 0)) + 1
    hours = LONG_COOLDOWN_HOURS if failure_count >= LONG_COOLDOWN_FAILURES else cooldown_hours
    retry_at = _aware(observed_at) + timedelta(hours=hours)
    if annotation is None:
        annotation = Annotation(job_id=job.id, namespace=NAMESPACE, key=KEY)
        session.add(annotation)
    annotation.value_json = {
        "failureCount": failure_count,
        "lastFailureKind": kind,
        "lastFailureAt": _aware(observed_at).isoformat(),
        "retryAfter": retry_at.isoformat(),
    }
    annotation.updated_at = _aware(observed_at)
    return failure_count, retry_at


def clear_failure_cooldown(session: Session, job_id: int) -> None:
    annotation = _annotation(session, job_id)
    if annotation is not None:
        session.delete(annotation)


def active_failure_cooldowns(
    session: Session,
    job_ids: set[int],
    *,
    now: datetime | None = None,
) -> set[int]:
    if not job_ids:
        return set()
    current = _aware(now or datetime.now(UTC))
    annotations = session.scalars(
        select(Annotation).where(
            Annotation.job_id.in_(ids(job_ids)),
            Annotation.namespace == NAMESPACE,
            Annotation.key == KEY,
        )
    )
    active: set[int] = set()
    for annotation in annotations:
        raw = (annotation.value_json or {}).get("retryAfter")
        if not raw:
            continue
        try:
            retry_at = _aware(datetime.fromisoformat(str(raw)))
        except ValueError:
            continue
        if retry_at > current:
            active.add(annotation.job_id)
    return active
