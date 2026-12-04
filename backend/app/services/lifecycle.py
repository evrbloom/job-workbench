from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from sqlalchemy.orm import Session

from app.models.job import Job, JobLifecycleEvent

LifecycleStatus = Literal["active", "paused", "suspected_closed", "closed"]
LifecycleEvidence = Literal["detail_page", "platform_field", "absence", "stale_window"]


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def transition_job_lifecycle(
    session: Session,
    job: Job,
    to_status: LifecycleStatus,
    *,
    evidence: LifecycleEvidence,
    note: str | None,
    occurred_at: datetime,
) -> bool:
    """Apply one lifecycle transition and preserve its evidence exactly once."""

    occurred_at = _utc(occurred_at)
    normalized_note = " ".join((note or "").split())[:50] or None
    from_status = job.lifecycle_status
    if from_status == to_status:
        return False

    job.lifecycle_status = to_status
    job.lifecycle_evidence = evidence
    job.lifecycle_note = normalized_note
    job.lifecycle_changed_at = occurred_at
    if to_status == "active":
        job.closed_at = None
    elif to_status in {"paused", "closed"} and job.closed_at is None:
        job.closed_at = occurred_at
    session.add(
        JobLifecycleEvent(
            job_id=job.id,
            from_status=from_status,
            to_status=to_status,
            evidence=evidence,
            note=normalized_note,
            occurred_at=occurred_at,
        )
    )
    return True


def apply_platform_lifecycle(
    session: Session,
    job: Job,
    *,
    observed_at: datetime,
    appeared_in_search: bool,
) -> bool:
    """Translate shared platform status fields into the common lifecycle."""

    explicitly_invalid = job.invalid_status is True or (
        job.job_valid_status is not None and job.job_valid_status <= 0
    )
    if explicitly_invalid:
        return transition_job_lifecycle(
            session,
            job,
            "closed",
            evidence="platform_field",
            note=job.job_status_desc or "平台状态字段显示失效",
            occurred_at=observed_at,
        )
    restorable_presence = job.lifecycle_status == "paused" or (
        job.lifecycle_status == "suspected_closed" and job.lifecycle_evidence == "stale_window"
    )
    if appeared_in_search and restorable_presence:
        evidence: LifecycleEvidence = (
            "stale_window" if job.lifecycle_status == "suspected_closed" else "platform_field"
        )
        return transition_job_lifecycle(
            session,
            job,
            "active",
            evidence=evidence,
            note="再次出现在搜索结果",
            occurred_at=observed_at,
        )
    return False
