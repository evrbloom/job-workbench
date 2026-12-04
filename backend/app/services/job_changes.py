from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.job import Job, JobLifecycleEvent, JobRefreshEvent, JobSnapshot
from app.services.change_values import JD_FIELDS, change_level

ChangeLevel = Literal["important", "general"]
LIFECYCLE_SNAPSHOT_FIELDS = {
    "lifecycle_status",
    "lifecycle_evidence",
    "lifecycle_note",
}


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _detail(field: str, old_value: Any, new_value: Any) -> dict[str, Any]:
    if field in JD_FIELDS and isinstance(old_value, dict) and isinstance(new_value, dict):
        return {
            "field": field,
            "oldValue": old_value.get("excerpt"),
            "newValue": new_value.get("excerpt"),
            "oldLength": old_value.get("length"),
            "newLength": new_value.get("length"),
            "similarity": new_value.get("similarity"),
            "truncated": bool(old_value.get("truncated") or new_value.get("truncated")),
        }
    return {
        "field": field,
        "oldValue": old_value,
        "newValue": new_value,
        "oldLength": None,
        "newLength": None,
        "similarity": None,
        "truncated": False,
    }


def _item(
    job: Job,
    *,
    event_id: str,
    source_event: str,
    changed_at: datetime,
    level: ChangeLevel,
    changes: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "id": event_id,
        "jobId": job.id,
        "source": job.source,
        "sourceJobId": job.source_job_id,
        "title": job.title,
        "company": job.company,
        "canonicalUrl": job.canonical_url,
        "level": level,
        "sourceEvent": source_event,
        "changedAt": _aware(changed_at),
        "changes": changes,
    }


def job_changes(
    session: Session,
    *,
    since: datetime,
    level: ChangeLevel | None = None,
    source: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    since_utc = _aware(since)
    scan_limit = min(limit * 5, 2_500)
    items: list[dict[str, Any]] = []

    snapshot_statement = (
        select(JobSnapshot, Job)
        .join(Job, Job.id == JobSnapshot.job_id)
        .where(JobSnapshot.captured_at >= since_utc)
        .order_by(JobSnapshot.captured_at.desc(), JobSnapshot.id.desc())
        .limit(scan_limit)
    )
    if source:
        snapshot_statement = snapshot_statement.where(Job.source == source)
    for snapshot, job in session.execute(snapshot_statement):
        old_values = dict(snapshot.old_values_json or {})
        new_values = dict(snapshot.new_values_json or {})
        fields = sorted((set(old_values) | set(new_values)) - LIFECYCLE_SNAPSHOT_FIELDS)
        if not fields:
            continue
        item_level = change_level(
            {field: old_values.get(field) for field in fields},
            {field: new_values.get(field) for field in fields},
        )
        if level and item_level != level:
            continue
        items.append(
            _item(
                job,
                event_id=f"snapshot:{snapshot.id}",
                source_event="snapshot",
                changed_at=snapshot.captured_at,
                level=item_level,  # type: ignore[arg-type]
                changes=[
                    _detail(field, old_values.get(field), new_values.get(field)) for field in fields
                ],
            )
        )

    lifecycle_statement = (
        select(JobLifecycleEvent, Job)
        .join(Job, Job.id == JobLifecycleEvent.job_id)
        .where(JobLifecycleEvent.occurred_at >= since_utc)
        .order_by(JobLifecycleEvent.occurred_at.desc(), JobLifecycleEvent.id.desc())
        .limit(scan_limit)
    )
    if source:
        lifecycle_statement = lifecycle_statement.where(Job.source == source)
    if level in {None, "important"}:
        for event, job in session.execute(lifecycle_statement):
            items.append(
                _item(
                    job,
                    event_id=f"lifecycle:{event.id}",
                    source_event="lifecycle",
                    changed_at=event.occurred_at,
                    level="important",
                    changes=[_detail("lifecycle_status", event.from_status, event.to_status)],
                )
            )

    refresh_statement = (
        select(JobRefreshEvent, Job)
        .join(Job, Job.id == JobRefreshEvent.job_id)
        .where(JobRefreshEvent.observed_at >= since_utc)
        .order_by(JobRefreshEvent.observed_at.desc(), JobRefreshEvent.id.desc())
        .limit(scan_limit)
    )
    if source:
        refresh_statement = refresh_statement.where(Job.source == source)
    if level in {None, "general"}:
        for event, job in session.execute(refresh_statement):
            previous = session.scalar(
                select(JobRefreshEvent.posted_at)
                .where(
                    JobRefreshEvent.job_id == event.job_id,
                    JobRefreshEvent.observed_at < event.observed_at,
                )
                .order_by(JobRefreshEvent.observed_at.desc(), JobRefreshEvent.id.desc())
                .limit(1)
            )
            items.append(
                _item(
                    job,
                    event_id=f"refresh:{event.id}",
                    source_event="refresh",
                    changed_at=event.observed_at,
                    level="general",
                    changes=[
                        _detail(
                            "posted_at",
                            _aware(previous).isoformat() if previous else None,
                            _aware(event.posted_at).isoformat(),
                        )
                    ],
                )
            )

    items.sort(key=lambda item: (item["changedAt"], item["id"]), reverse=True)
    selected = items[:limit]
    return {"items": selected, "total": len(selected)}
