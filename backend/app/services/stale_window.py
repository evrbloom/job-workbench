from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.job import Annotation, Job
from app.services.lifecycle import transition_job_lifecycle
from app.sources.config import site_config

NAMESPACE = "job_hunter"
KEY_PREFIX = "stale_window_operation:"


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@dataclass(frozen=True)
class StaleWindowStatus:
    source: str
    cutoff: str
    matched: int
    baseline_applied: bool
    completed_flow_days: int
    required_flow_days: int
    guard_passed: bool
    reason: str | None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class StaleWindowOperationResult:
    action: str
    source: str
    cutoff: str
    matched: int
    changed: int
    operation_id: str | None
    baseline_applied: bool
    completed_flow_days: int
    required_flow_days: int
    guard_passed: bool
    reason: str | None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _candidates(session: Session, source: str, cutoff: datetime) -> list[Job]:
    return list(
        session.scalars(
            select(Job)
            .where(
                Job.source == source,
                Job.lifecycle_status == "active",
                Job.last_seen_at < cutoff,
            )
            .order_by(Job.last_seen_at, Job.id)
        )
    )


def _operation_annotations(session: Session, source: str) -> list[Annotation]:
    return list(
        session.scalars(
            select(Annotation)
            .join(Job, Job.id == Annotation.job_id)
            .where(
                Annotation.namespace == NAMESPACE,
                Annotation.key.like(f"{KEY_PREFIX}%"),
                Job.source == source,
            )
        )
    )


def stale_window_baseline_applied(session: Session, source: str) -> bool:
    return any(
        not (annotation.value_json or {}).get("rolledBackAt")
        for annotation in _operation_annotations(session, source)
    )


def completed_flow_days(
    session: Session,
    *,
    source: str,
    now: datetime,
    window_days: int,
) -> int:
    from app.services.search_lifecycle import complete_days

    return len(complete_days(session, source, _aware(now), window_days))


def stale_window_status(
    session: Session,
    *,
    source: str,
    now: datetime | None = None,
) -> StaleWindowStatus:
    current = _aware(now or datetime.now(UTC))
    config = site_config(source)
    cutoff = current - timedelta(days=config.active_window_days)
    matched = len(_candidates(session, source, cutoff)) if config.active_window_days else 0
    baseline_applied = stale_window_baseline_applied(session, source)
    flow_days = completed_flow_days(
        session,
        source=source,
        now=current,
        window_days=config.active_window_days,
    )
    required = config.stale_window_min_flow_days
    guard_passed = config.active_window_days > 0 and flow_days >= required
    reason = None
    if config.active_window_days <= 0:
        reason = "window_not_configured"
    elif not baseline_applied:
        reason = "baseline_not_applied"
    elif not guard_passed:
        reason = "insufficient_completed_flow_days"
    return StaleWindowStatus(
        source=source,
        cutoff=cutoff.isoformat(),
        matched=matched,
        baseline_applied=baseline_applied,
        completed_flow_days=flow_days,
        required_flow_days=required,
        guard_passed=guard_passed,
        reason=reason,
    )


def settle_stale_window(
    session: Session,
    *,
    source: str,
    occurred_at: datetime,
) -> dict[str, object]:
    status = stale_window_status(session, source=source, now=occurred_at)
    if status.reason is not None:
        return {**status.to_dict(), "changed": 0}
    cutoff = datetime.fromisoformat(status.cutoff)
    changed = 0
    from app.services.search_lifecycle import complete_day_evidence, complete_days, known_identities

    evidence = complete_day_evidence(
        session, source, _aware(occurred_at), site_config(source).active_window_days
    )
    known_scopes = known_identities(session, source)
    for job in _candidates(session, source, cutoff):
        if (
            len(
                complete_days(
                    session,
                    source,
                    _aware(occurred_at),
                    site_config(source).active_window_days,
                    job,
                    evidence=evidence,
                    known_scopes=known_scopes,
                )
            )
            < site_config(source).stale_window_min_flow_days
        ):
            continue
        changed += transition_job_lifecycle(
            session,
            job,
            "suspected_closed",
            evidence="stale_window",
            note=f"超过 {site_config(source).active_window_days} 天未出现",
            occurred_at=occurred_at,
        )
    return {**status.to_dict(), "matched": changed, "changed": changed}


def apply_stale_window(
    session: Session,
    *,
    source: str,
    apply: bool = False,
    rollback_operation_id: str | None = None,
    now: datetime | None = None,
    operation_id: str | None = None,
) -> StaleWindowOperationResult:
    current = _aware(now or datetime.now(UTC))
    status = stale_window_status(session, source=source, now=current)
    cutoff = datetime.fromisoformat(status.cutoff)

    if rollback_operation_id:
        annotations = [
            annotation
            for annotation in _operation_annotations(session, source)
            if (annotation.value_json or {}).get("operationId") == rollback_operation_id
            and not (annotation.value_json or {}).get("rolledBackAt")
        ]
        changed = 0
        for annotation in annotations:
            value = dict(annotation.value_json or {})
            if not value.get("markerOnly"):
                job = session.get(Job, annotation.job_id)
                applied_at = value.get("lifecycleChangedAt")
                if (
                    job is not None
                    and job.lifecycle_status == "suspected_closed"
                    and job.lifecycle_evidence == "stale_window"
                    and job.lifecycle_changed_at is not None
                    and _aware(job.lifecycle_changed_at).isoformat() == applied_at
                ):
                    changed += transition_job_lifecycle(
                        session,
                        job,
                        "active",
                        evidence="stale_window",
                        note=f"回退窗口操作 {rollback_operation_id[:8]}",
                        occurred_at=current,
                    )
            value["rolledBackAt"] = current.isoformat()
            annotation.value_json = value
            annotation.updated_at = current
        return StaleWindowOperationResult(
            action="rollback",
            source=source,
            cutoff=status.cutoff,
            matched=len(annotations),
            changed=changed,
            operation_id=rollback_operation_id,
            baseline_applied=stale_window_baseline_applied(session, source),
            completed_flow_days=status.completed_flow_days,
            required_flow_days=status.required_flow_days,
            guard_passed=status.guard_passed,
            reason=None if annotations else "operation_not_found",
        )

    candidates = _candidates(session, source, cutoff)
    result_operation_id = operation_id or (str(uuid4()) if apply else None)
    changed = 0
    if apply:
        if not status.guard_passed:
            raise ValueError("stale window activity guard is not satisfied")
        assert result_operation_id is not None
        key = f"{KEY_PREFIX}{result_operation_id}"
        from app.services.search_lifecycle import (
            complete_day_evidence,
            complete_days,
            known_identities,
        )

        evidence = complete_day_evidence(
            session, source, current, site_config(source).active_window_days
        )
        known_scopes = known_identities(session, source)
        for job in candidates:
            if (
                len(
                    complete_days(
                        session,
                        source,
                        current,
                        site_config(source).active_window_days,
                        job,
                        evidence=evidence,
                        known_scopes=known_scopes,
                    )
                )
                < site_config(source).stale_window_min_flow_days
            ):
                continue
            previous_status = job.lifecycle_status
            previous_evidence = job.lifecycle_evidence
            previous_note = job.lifecycle_note
            if transition_job_lifecycle(
                session,
                job,
                "suspected_closed",
                evidence="stale_window",
                note=f"窗口基线 {result_operation_id[:8]}",
                occurred_at=current,
            ):
                changed += 1
                session.add(
                    Annotation(
                        job_id=job.id,
                        namespace=NAMESPACE,
                        key=key,
                        value_json={
                            "operationId": result_operation_id,
                            "cutoff": status.cutoff,
                            "appliedAt": current.isoformat(),
                            "lifecycleChangedAt": current.isoformat(),
                            "previousStatus": previous_status,
                            "previousEvidence": previous_evidence,
                            "previousNote": previous_note,
                            "markerOnly": False,
                        },
                        updated_at=current,
                    )
                )
        if changed == 0:
            marker_job_id = session.scalar(
                select(Job.id).where(Job.source == source).order_by(Job.id).limit(1)
            )
            if marker_job_id is not None:
                session.add(
                    Annotation(
                        job_id=marker_job_id,
                        namespace=NAMESPACE,
                        key=key,
                        value_json={
                            "operationId": result_operation_id,
                            "cutoff": status.cutoff,
                            "appliedAt": current.isoformat(),
                            "markerOnly": True,
                        },
                        updated_at=current,
                    )
                )
    return StaleWindowOperationResult(
        action="apply" if apply else "preview",
        source=source,
        cutoff=status.cutoff,
        matched=len(candidates),
        changed=changed,
        operation_id=result_operation_id,
        baseline_applied=apply or status.baseline_applied,
        completed_flow_days=status.completed_flow_days,
        required_flow_days=status.required_flow_days,
        guard_passed=status.guard_passed,
        reason=None if apply else status.reason,
    )
