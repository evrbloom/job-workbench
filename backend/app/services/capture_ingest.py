from __future__ import annotations

import gzip
import hashlib
import json
import logging
import re
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.job import (
    CaptureAnomaly,
    Company,
    InteractionEvent,
    Job,
    JobRelationFlag,
    JobSnapshot,
    RawResponse,
    Recruiter,
    RecruiterActivity,
    RiskPermit,
)
from app.schemas import CaptureBatchRequest, CaptureBatchResult, CaptureInput, CaptureItemResult
from app.services.change_values import capture_job_values, snapshot_change_values
from app.services.dedup import description_hash, job_fingerprint
from app.services.detail_failure_cooldown import clear_failure_cooldown
from app.services.detail_quality import record_detail_attempt
from app.services.job_rules import apply_job_rules
from app.services.lifecycle import apply_platform_lifecycle
from app.services.match_score import apply_match_score
from app.services.risk import block_flow_for_risk_brake, consume_permit, record_risk_event
from app.services.search_runs import block_run_for_capture, process_search_capture
from app.services.snapshot_policy import record_refresh_event, substantive_snapshot_fields
from app.sources.config import site_config
from app.sources.detail_merge import normalize_detail_identity
from app.sources.registry import (
    apply_pending_detail_lifecycle,
    parse_capture,
    parser_version,
)
from app.sources.types import (
    ParsedCapture,
    ParsedItemFailure,
    ParsedJob,
    SiteSource,
)

logger = logging.getLogger("job_hunter.services.capture_ingest")


@dataclass
class ApplyResult:
    created: int = 0
    updated: int = 0
    job_ids: list[int | None] = dataclass_field(default_factory=list)
    # (position, reason) for items whose database write failed; the rest of the page is kept.
    write_failures: list[tuple[int, dict[str, str | int]]] = dataclass_field(default_factory=list)
    created_flags: list[bool] = dataclass_field(default_factory=list)
    jd_completed_ids: list[int] = dataclass_field(default_factory=list)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _same_stored_value(current: Any, incoming: Any) -> bool:
    if isinstance(current, datetime) and isinstance(incoming, datetime):
        return _as_utc(current) == _as_utc(incoming)
    return current == incoming


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _stored_body(capture: CaptureInput) -> dict[str, Any] | list[Any]:
    if capture.endpoint_key == "status":
        return (
            {"kind": "non_json", "httpStatus": capture.http_status}
            if capture.kind == "non_json"
            else {"code": capture.code}
        )
    if capture.body is not None:
        return capture.body
    return {"code": capture.code}


def _capture_hash(capture: CaptureInput, body: dict[str, Any] | list[Any]) -> str:
    payload = {
        "source": capture.source,
        "endpointKey": capture.endpoint_key,
        "path": capture.path,
        "params": capture.sanitized_params,
        "httpStatus": capture.http_status,
        "body": body,
        "pageLoadId": capture.page_load_id,
        "seq": capture.seq,
        "origin": capture.origin,
        "permitId": capture.permit_id,
    }
    if capture.standalone_execution is not None:
        payload["standaloneExecution"] = capture.standalone_execution.model_dump(mode="json")
    return hashlib.sha256(_canonical_json(payload)).hexdigest()


def decode_raw_body(raw: RawResponse) -> dict[str, Any] | list[Any]:
    value = json.loads(gzip.decompress(raw.body_gz).decode("utf-8"))
    if not isinstance(value, (dict, list)):
        raise TypeError("stored raw response is not a JSON object or array")
    return value


def _safe_database_failure(error: SQLAlchemyError) -> dict[str, str | int]:
    """Return diagnostic metadata without SQL text, parameters, or row values."""

    result: dict[str, str | int] = {"errorType": type(error).__name__}
    original = getattr(error, "orig", None)
    if original is None:
        return result
    result["databaseErrorType"] = type(original).__name__
    error_name = getattr(original, "sqlite_errorname", None)
    error_code = getattr(original, "sqlite_errorcode", None)
    if isinstance(error_name, str):
        result["databaseErrorName"] = error_name
    if isinstance(error_code, int):
        result["databaseErrorCode"] = error_code

    # SQLite exposes constraint columns in the message but may append values to
    # other error forms. Accept only a conservative identifier-only suffix.
    match = re.fullmatch(
        r"(?:UNIQUE|NOT NULL|CHECK|FOREIGN KEY) constraint failed(?:: )?"
        r"([A-Za-z_][A-Za-z0-9_.]*(?:, [A-Za-z_][A-Za-z0-9_.]*)*)?",
        str(original),
    )
    if match and match.group(1):
        result["constraint"] = match.group(1)
    return result


def _upsert_company(
    session: Session, source: SiteSource, parsed: ParsedJob, observed_at: datetime
) -> Company | None:
    if parsed.company is None:
        return None
    source_id = parsed.company.source_company_id
    company = session.scalar(
        select(Company).where(Company.source == source, Company.source_company_id == source_id)
    )
    if company is None:
        company = Company(
            source=source,
            source_company_id=source_id,
            first_seen_at=observed_at,
            last_seen_at=observed_at,
            **parsed.company.values,
        )
        session.add(company)
        session.flush()
        return company
    for field, value in parsed.company.values.items():
        if value is not None:
            setattr(company, field, value)
    company.last_seen_at = max(_as_utc(company.last_seen_at), observed_at)
    return company


def _upsert_recruiter(
    session: Session,
    source: SiteSource,
    parsed: ParsedJob,
    company: Company | None,
    observed_at: datetime,
) -> Recruiter | None:
    if parsed.recruiter is None:
        return None
    source_id = parsed.recruiter.source_recruiter_id
    recruiter = session.scalar(
        select(Recruiter).where(
            Recruiter.source == source, Recruiter.source_recruiter_id == source_id
        )
    )
    if recruiter is None:
        recruiter = Recruiter(
            source=source,
            source_recruiter_id=source_id,
            company_id=company.id if company else None,
            first_seen_at=observed_at,
            last_seen_at=observed_at,
            **parsed.recruiter.values,
        )
        session.add(recruiter)
        session.flush()
    else:
        for field, value in parsed.recruiter.values.items():
            if value is not None:
                setattr(recruiter, field, value)
        recruiter.company_id = company.id if company else None
        recruiter.last_seen_at = max(_as_utc(recruiter.last_seen_at), observed_at)

    if parsed.recruiter.active_text is not None or parsed.recruiter.is_online is not None:
        exact = session.scalar(
            select(RecruiterActivity.id).where(
                RecruiterActivity.recruiter_id == recruiter.id,
                RecruiterActivity.observed_at == observed_at,
                RecruiterActivity.active_text == parsed.recruiter.active_text,
                RecruiterActivity.is_online == parsed.recruiter.is_online,
            )
        )
        if exact:
            return recruiter
        latest = session.scalar(
            select(RecruiterActivity)
            .where(RecruiterActivity.recruiter_id == recruiter.id)
            .order_by(RecruiterActivity.observed_at.desc(), RecruiterActivity.id.desc())
            .limit(1)
        )
        current = (parsed.recruiter.active_text, parsed.recruiter.is_online)
        previous = (latest.active_text, latest.is_online) if latest else None
        if current != previous:
            session.add(
                RecruiterActivity(
                    recruiter_id=recruiter.id,
                    observed_at=observed_at,
                    active_text=parsed.recruiter.active_text,
                    is_online=parsed.recruiter.is_online,
                )
            )
            session.flush()
    return recruiter


def _snapshot(
    source: SiteSource,
    job: Job,
    parsed: ParsedJob,
    observed_at: datetime,
    changed_fields: list[str],
    old_values: dict[str, Any] | None = None,
    new_values: dict[str, Any] | None = None,
) -> JobSnapshot:
    return JobSnapshot(
        job=job,
        captured_at=observed_at,
        salary_text=job.salary_text,
        salary_min=job.salary_min,
        salary_max=job.salary_max,
        description_hash=description_hash(job.description),
        recruiter_name=job.recruiter_name,
        recruiter_id=job.recruiter_id,
        raw_json=parsed.raw_item,
        changed_fields=changed_fields,
        old_values_json=old_values or {},
        new_values_json=new_values or {},
        parser_version=parser_version(source),
    )


def _upsert_relation(
    session: Session,
    job: Job,
    relation: tuple[bool, bool] | None,
    observed_at: datetime,
) -> None:
    if relation is None:
        return
    exact = session.scalar(
        select(JobRelationFlag.id).where(
            JobRelationFlag.job_id == job.id,
            JobRelationFlag.observed_at == observed_at,
            JobRelationFlag.interested == relation[0],
            JobRelationFlag.already_applied == relation[1],
        )
    )
    if exact:
        return
    latest = session.scalar(
        select(JobRelationFlag)
        .where(JobRelationFlag.job_id == job.id)
        .order_by(JobRelationFlag.observed_at.desc(), JobRelationFlag.id.desc())
        .limit(1)
    )
    previous = (latest.interested, latest.already_applied) if latest else None
    if relation != previous:
        session.add(
            JobRelationFlag(
                job_id=job.id,
                observed_at=observed_at,
                interested=relation[0],
                already_applied=relation[1],
            )
        )
        session.flush()


def _upsert_job(
    session: Session,
    source: SiteSource,
    parsed: ParsedJob,
    observed_at: datetime,
    *,
    reparse: bool,
) -> tuple[Job, bool, bool, bool]:
    parsed = normalize_detail_identity(session, source, parsed)
    company = _upsert_company(session, source, parsed, observed_at)
    recruiter = _upsert_recruiter(session, source, parsed, company, observed_at)
    values = {
        **parsed.values,
        "company_id": company.id if company else None,
        "recruiter_id": recruiter.id if recruiter else None,
    }
    values.pop("last_seen_at", None)
    is_dom_detail = values.get("capture_method") == "dom"
    fingerprint = job_fingerprint(
        company=str(values["company"]),
        title=str(values["title"]),
        city=values.get("city"),
    )
    job = session.scalar(
        select(Job).where(Job.source == source, Job.source_job_id == parsed.source_job_id)
    )
    if job is None:
        job = Job(
            source=source,
            source_job_id=parsed.source_job_id,
            fingerprint=fingerprint,
            first_seen_at=observed_at,
            last_seen_at=observed_at,
            tags=values.pop("tags", []),
            benefits=values.pop("benefits", []),
            skills_json=values.pop("skills_json", []),
            **values,
        )
        session.add(job)
        session.flush()
        apply_job_rules(job, company)
        apply_match_score(job)
        apply_platform_lifecycle(
            session,
            job,
            observed_at=observed_at,
            appeared_in_search=not is_dom_detail,
        )
        if is_dom_detail:
            apply_pending_detail_lifecycle(session, job)
        session.add(_snapshot(source, job, parsed, observed_at, []))
        _upsert_relation(session, job, parsed.relation, observed_at)
        return job, True, False, job.detail_fetched_at is not None

    observed_at = _as_utc(observed_at)
    had_detail = job.detail_fetched_at is not None
    existing_last_seen = _as_utc(job.last_seen_at) if job.last_seen_at is not None else None
    if not is_dom_detail and existing_last_seen is not None and observed_at < existing_last_seen:
        job.first_seen_at = (
            min(_as_utc(job.first_seen_at), observed_at)
            if job.first_seen_at is not None
            else observed_at
        )
        if not reparse:
            job.capture_count += 1
        _upsert_relation(session, job, parsed.relation, observed_at)
        return job, False, False, False

    before_values = capture_job_values(job)
    if is_dom_detail:
        dom_detail_fields = {
            "canonical_url",
            "description",
            "responsibilities",
            "requirements",
            "detail_fetched_at",
            "capture_method",
            "parser_version",
        }
        if job.capture_method == "api" and job.detail_fetched_at is not None:
            # DOM is a lower-fidelity fallback and must not replace API fields,
            # but a successfully parsed visit still refreshes the detail clock.
            values = {"detail_fetched_at": values.get("detail_fetched_at", observed_at)}
        else:
            values = {key: value for key, value in values.items() if key in dom_detail_fields}

    changed_fields: list[str] = []
    for field, value in values.items():
        if value is None:
            continue
        if not _same_stored_value(getattr(job, field), value):
            setattr(job, field, value)
            changed_fields.append(field)
    if not is_dom_detail and job.fingerprint != fingerprint:
        job.fingerprint = fingerprint
        changed_fields.append("fingerprint")
    if not reparse:
        job.capture_count += 1
    if not is_dom_detail:
        job.last_seen_at = max(_as_utc(job.last_seen_at), observed_at)
    if apply_job_rules(job, company):
        changed_fields.extend(["exclude_flags_json", "flag_evidence_json", "rule_version"])
    apply_match_score(job)
    if apply_platform_lifecycle(
        session,
        job,
        observed_at=observed_at,
        appeared_in_search=not is_dom_detail,
    ):
        changed_fields.extend(["lifecycle_status", "lifecycle_evidence", "lifecycle_note"])
    if is_dom_detail and apply_pending_detail_lifecycle(session, job):
        changed_fields.extend(["lifecycle_status", "lifecycle_evidence", "lifecycle_note"])
    if not reparse and "posted_at" in changed_fields and job.posted_at is not None:
        record_refresh_event(
            session,
            job=job,
            source=source,
            observed_at=observed_at,
            posted_at=job.posted_at,
        )
    snapshot_fields = substantive_snapshot_fields(changed_fields)
    if snapshot_fields and not reparse:
        old_values, new_values = snapshot_change_values(before_values, job, snapshot_fields)
        session.add(
            _snapshot(
                source,
                job,
                parsed,
                observed_at,
                snapshot_fields,
                old_values,
                new_values,
            )
        )
    _upsert_relation(session, job, parsed.relation, observed_at)
    return job, False, bool(changed_fields), not had_detail and job.detail_fetched_at is not None


def apply_parsed_capture(
    session: Session,
    source: SiteSource,
    parsed: ParsedCapture,
    observed_at: datetime,
    *,
    reparse: bool = False,
) -> ApplyResult:
    result = ApplyResult()
    for position, item in enumerate(parsed.items, start=1):
        if isinstance(item, ParsedItemFailure):
            result.job_ids.append(None)
            result.created_flags.append(False)
            continue
        try:
            # One savepoint per job: a database error on one item must not roll back
            # the whole page (T-20261016-012).
            with session.begin_nested():
                job, created, updated, jd_completed = _upsert_job(
                    session, source, item, observed_at, reparse=reparse
                )
        except SQLAlchemyError as error:
            result.job_ids.append(None)
            result.created_flags.append(False)
            result.write_failures.append((position, _safe_database_failure(error)))
            continue
        result.created += int(created)
        result.updated += int(updated)
        result.job_ids.append(job.id)
        result.created_flags.append(created)
        if jd_completed:
            result.jd_completed_ids.append(job.id)
    return result


def _record_business_anomaly(session: Session, capture: CaptureInput) -> None:
    if capture.code in (None, 0):
        return
    session.add(
        CaptureAnomaly(
            source=capture.source,
            kind=(
                "login_expired"
                if capture.code in site_config(capture.source).login_expired_codes
                else "business_status"
            ),
            url=capture.path,
            detail=json.dumps(
                {
                    "code": capture.code,
                    "pageLoadId": capture.page_load_id,
                    "seq": capture.seq,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            occurred_at=_as_utc(capture.received_at),
        )
    )


def _record_status_anomaly(session: Session, capture: CaptureInput) -> None:
    if capture.kind == "non_json":
        session.add(
            CaptureAnomaly(
                source=capture.source,
                kind="non_json",
                url=capture.path,
                detail=json.dumps(
                    {"pageLoadId": capture.page_load_id, "seq": capture.seq},
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                occurred_at=_as_utc(capture.received_at),
            )
        )
        return
    if capture.code in (None, 0):
        return
    session.add(
        CaptureAnomaly(
            source=capture.source,
            kind=(
                "login_expired"
                if capture.code in site_config(capture.source).login_expired_codes
                else "status_code"
            ),
            url=capture.path,
            detail=json.dumps(
                {
                    "code": capture.code,
                    "pageLoadId": capture.page_load_id,
                    "seq": capture.seq,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            occurred_at=_as_utc(capture.received_at),
        )
    )


def _within_login_expired_episode(session: Session, capture: CaptureInput) -> bool:
    config = site_config(capture.source)
    if capture.code != 37 or config.login_expired_window_minutes <= 0:
        return False
    occurred_at = _as_utc(capture.received_at)
    cutoff = occurred_at - timedelta(minutes=config.login_expired_window_minutes)
    expired_at = session.scalar(
        select(CaptureAnomaly.occurred_at)
        .where(
            CaptureAnomaly.source == capture.source,
            CaptureAnomaly.kind == "login_expired",
            CaptureAnomaly.occurred_at >= cutoff,
            CaptureAnomaly.occurred_at <= occurred_at,
        )
        .order_by(CaptureAnomaly.occurred_at.desc(), CaptureAnomaly.id.desc())
        .limit(1)
    )
    if expired_at is None:
        return False
    restored = session.scalar(
        select(RawResponse.id)
        .where(
            RawResponse.source == capture.source,
            RawResponse.received_at > expired_at,
            RawResponse.received_at <= occurred_at,
            RawResponse.parse_status.in_(("parsed", "partial")),
        )
        .limit(1)
    )
    return restored is None


def _classify_apply_outcome(
    parsed: ParsedCapture,
    applied: ApplyResult,
) -> tuple[Literal["parsed", "partial", "failed"], str | None]:
    failure_details = [f"pos {failure.position}: parse_failed" for failure in parsed.failures]
    failure_details.extend(
        f"pos {position}: write_failed ({error.get('errorType', 'SQLAlchemyError')})"
        for position, error in applied.write_failures
    )
    if not failure_details:
        return "parsed", None
    succeeded = sum(job_id is not None for job_id in applied.job_ids)
    summary = "; ".join(failure_details)[:1000]
    if succeeded > 0:
        return "partial", summary
    return "failed", summary


def _record_raw_item_failures(
    session: Session,
    raw: RawResponse,
    parsed: ParsedCapture,
    applied: ApplyResult | None = None,
    *,
    source: str | None = None,
    page_url: str | None = None,
    occurred_at: datetime | None = None,
    run_id: int | None = None,
) -> None:
    anomaly_source = source or raw.source
    anomaly_url = page_url if page_url is not None else raw.page_url
    anomaly_time = _as_utc(occurred_at or raw.received_at)
    for position, error in applied.write_failures if applied else []:
        session.add(
            CaptureAnomaly(
                source=anomaly_source,
                kind="item_write_failed",
                run_id=run_id,
                url=anomaly_url,
                detail=json.dumps(
                    {"position": position, "rawResponseId": raw.id, "error": error},
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                occurred_at=anomaly_time,
            )
        )
    for failure in parsed.failures:
        session.add(
            CaptureAnomaly(
                source=anomaly_source,
                kind="item_parse_failed",
                run_id=run_id,
                url=anomaly_url,
                detail=json.dumps(
                    {
                        "position": failure.position,
                        "rawResponseId": raw.id,
                        "reason": failure.reason,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                occurred_at=anomaly_time,
            )
        )
    for position, job in enumerate(parsed.jobs, start=1):
        for kind in job.anomalies:
            session.add(
                CaptureAnomaly(
                    source=anomaly_source,
                    kind=kind,
                    run_id=run_id,
                    url=job.values.get("canonical_url"),
                    detail=json.dumps(
                        {"position": position, "rawResponseId": raw.id},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                    occurred_at=anomaly_time,
                )
            )


def _record_item_failures(
    session: Session,
    raw: RawResponse,
    capture: CaptureInput,
    parsed: ParsedCapture,
    applied: ApplyResult | None = None,
    *,
    run_id: int | None = None,
) -> None:
    _record_raw_item_failures(
        session,
        raw,
        parsed,
        applied,
        source=capture.source,
        page_url=capture.page_url,
        occurred_at=capture.received_at,
        run_id=run_id,
    )


def _record_detail_views(
    session: Session,
    capture: CaptureInput,
    applied: ApplyResult,
    observed_at: datetime,
) -> None:
    if capture.endpoint_key not in {"detail", "detail_dom"}:
        return
    for job_id in applied.job_ids:
        if job_id is None:
            continue
        job = session.get(Job, job_id)
        if job is None:
            continue
        # This runs only for successfully parsed detail/detail_dom captures.
        # Keep it next to viewed_detail so reparsing stored responses cannot
        # manufacture extraction attempts.
        job.detail_fetched_at = observed_at
        historical_exit = job.auto_jd_excluded_at
        record_detail_attempt(session, job, observed_at)
        if capture.standalone_execution and historical_exit is not None:
            job.auto_jd_excluded_at = historical_exit
        clear_failure_cooldown(session, job.id)
        receipt = capture.permit_id if capture.standalone_execution else None
        duplicate_receipt = receipt and session.scalar(
            select(InteractionEvent.id).where(InteractionEvent.risk_permit_id == receipt)
        )
        if duplicate_receipt:
            continue
        session.add(
            InteractionEvent(
                source=capture.source,
                job_id=job.id,
                recruiter_id=job.recruiter_id,
                company_id=job.company_id,
                event_type="viewed_detail",
                origin=capture.origin,
                detail_trigger=capture.detail_trigger or "unknown",
                endpoint_key=capture.endpoint_key,
                page_load_id=capture.page_load_id,
                risk_permit_id=receipt,
                occurred_at=observed_at,
            )
        )
        if capture.origin == "auto":
            consume_permit(
                session,
                capture.permit_id,
                source=capture.source,
                now=observed_at,
            )


def _record_jd_completions(
    session: Session,
    capture: CaptureInput,
    applied: ApplyResult,
    observed_at: datetime,
) -> None:
    for job_id in applied.jd_completed_ids:
        session.add(
            InteractionEvent(
                source=capture.source,
                job_id=job_id,
                event_type="completed_jd",
                origin=capture.origin,
                # Keep request activity on viewed_detail/list automation events. This
                # derived metric must not double-count the underlying request.
                endpoint_key=None,
                page_load_id=capture.page_load_id,
                occurred_at=observed_at,
            )
        )


def _record_capture_risk(session: Session, capture: CaptureInput) -> None:
    config = site_config(capture.source)
    if capture.code in config.known_benign_codes.get(capture.path, ()):
        return
    if capture.endpoint_key == "status" and _within_login_expired_episode(session, capture):
        return
    kind = None
    if capture.code in config.verification_codes or (
        capture.kind == "non_json" and capture.origin == "auto"
    ):
        kind = "verification"
    elif capture.code in config.rate_limit_codes:
        kind = "rate_limit"
    elif capture.code in config.forced_logout_codes:
        kind = "forced_logout"
    if kind is not None:
        result = record_risk_event(
            session,
            source=capture.source,
            kind=kind,
            origin="detected",
            occurred_at=capture.received_at,
            detail={"code": capture.code, "path": capture.path},
        )
        block_flow_for_risk_brake(session, source=capture.source, event=result.event)


def ingest_captures(session: Session, request: CaptureBatchRequest) -> CaptureBatchResult:
    if request.captures:
        from sqlalchemy import text

        session.execute(text("BEGIN IMMEDIATE"))
    stored = duplicates = parsed_count = partial = failed = jobs_created = jobs_updated = 0
    item_results: list[CaptureItemResult] = []
    for capture in request.captures:
        try:
            if (
                site_config(capture.source).detail_trigger_classification != "none"
                and capture.endpoint_key == "detail"
            ):
                logger.info(
                    "capture.detail_trigger",
                    extra={
                        "detail_trigger": capture.detail_trigger or "unknown",
                        "page_elapsed_ms": capture.page_elapsed_ms,
                    },
                )
            config = site_config(capture.source)
            if (
                capture.endpoint_key == "status"
                and capture.path not in config.search_response_paths
                and capture.code not in config.verification_codes
            ):
                if capture.code not in config.known_benign_codes.get(capture.path, ()):
                    _record_capture_risk(session, capture)
                    block_run_for_capture(session, capture)
                    _record_status_anomaly(session, capture)
                item_results.append(
                    CaptureItemResult(
                        page_load_id=capture.page_load_id,
                        seq=capture.seq,
                        endpoint_key=capture.endpoint_key,
                        status="skipped",
                    )
                )
                continue
            body = _stored_body(capture)
            content_hash = _capture_hash(capture, body)
            if session.scalar(
                select(RawResponse.id).where(RawResponse.content_hash == content_hash)
            ):
                duplicates += 1
                item_results.append(
                    CaptureItemResult(
                        page_load_id=capture.page_load_id,
                        seq=capture.seq,
                        endpoint_key=capture.endpoint_key,
                        status="duplicate",
                    )
                )
                continue
            raw = RawResponse(
                source=capture.source,
                endpoint_key=capture.endpoint_key,
                url_path=capture.path,
                params_json=capture.sanitized_params,
                http_status=capture.http_status,
                body_gz=gzip.compress(_canonical_json(body), mtime=0),
                content_hash=content_hash,
                received_at=_as_utc(capture.received_at),
                page_url=capture.page_url,
                page_load_id=capture.page_load_id,
                seq=capture.seq,
                parser_version=parser_version(capture.source),
            )
            session.add(raw)
            session.flush()
            stored += 1
            _record_capture_risk(session, capture)
            bound_permit = session.get(RiskPermit, capture.permit_id) if capture.permit_id else None
            if (
                capture.standalone_execution is not None
                or bound_permit
                and bound_permit.execution_claim_id
            ):
                from app.services.standalone_jd import capture_authorized

                if not capture.standalone_execution or not capture_authorized(session, capture):
                    raw.parse_status = "skipped"
                    item_results.append(
                        CaptureItemResult(
                            page_load_id=capture.page_load_id,
                            seq=capture.seq,
                            endpoint_key=capture.endpoint_key,
                            status="skipped",
                        )
                    )
                    continue
            if capture.endpoint_key == "status":
                raw.parse_status = "skipped"
                benign_codes = site_config(capture.source).known_benign_codes.get(capture.path, ())
                if capture.code in benign_codes:
                    item_results.append(
                        CaptureItemResult(
                            page_load_id=capture.page_load_id,
                            seq=capture.seq,
                            endpoint_key=capture.endpoint_key,
                            status="skipped",
                        )
                    )
                    continue
                if _within_login_expired_episode(session, capture):
                    _record_status_anomaly(session, capture)
                    item_results.append(
                        CaptureItemResult(
                            page_load_id=capture.page_load_id,
                            seq=capture.seq,
                            endpoint_key=capture.endpoint_key,
                            status="skipped",
                        )
                    )
                    continue
                block_run_for_capture(session, capture)
                _record_status_anomaly(session, capture)
                item_results.append(
                    CaptureItemResult(
                        page_load_id=capture.page_load_id,
                        seq=capture.seq,
                        endpoint_key=capture.endpoint_key,
                        status="skipped",
                    )
                )
                continue
            _record_business_anomaly(session, capture)
            block_run_for_capture(session, capture)
            if capture.code not in (None, 0):
                raw.parse_status = "skipped"
                item_results.append(
                    CaptureItemResult(
                        page_load_id=capture.page_load_id,
                        seq=capture.seq,
                        endpoint_key=capture.endpoint_key,
                        status="skipped",
                    )
                )
                continue
            try:
                with session.begin_nested():
                    parsed_capture = parse_capture(
                        capture.source, capture.endpoint_key, body, _as_utc(capture.received_at)
                    )
                    applied = apply_parsed_capture(
                        session, capture.source, parsed_capture, _as_utc(capture.received_at)
                    )
                    _record_detail_views(
                        session,
                        capture,
                        applied,
                        _as_utc(capture.received_at),
                    )
                    _record_jd_completions(
                        session,
                        capture,
                        applied,
                        _as_utc(capture.received_at),
                    )
                    run = None
                    if capture.endpoint_key == "search":
                        run = process_search_capture(
                            session,
                            raw=raw,
                            capture=capture,
                            parsed=parsed_capture,
                            applied=applied,
                        )
                    _record_item_failures(
                        session,
                        raw,
                        capture,
                        parsed_capture,
                        applied,
                        run_id=run.id if run else None,
                    )
                    jobs_created += applied.created
                    jobs_updated += applied.updated
                item_status, parse_error = _classify_apply_outcome(parsed_capture, applied)
                raw.parse_status = item_status
                raw.parse_error = parse_error
                if item_status == "parsed":
                    parsed_count += 1
                elif item_status == "partial":
                    partial += 1
                else:
                    failed += 1
                item_results.append(
                    CaptureItemResult(
                        page_load_id=capture.page_load_id,
                        seq=capture.seq,
                        endpoint_key=capture.endpoint_key,
                        status=item_status,
                        job_count=sum(job_id is not None for job_id in applied.job_ids),
                        jobs_created=applied.created,
                        jobs_updated=applied.updated,
                        jd_completed=len(applied.jd_completed_ids),
                    )
                )
            except Exception as error:  # noqa: BLE001 - raw data must survive any parser defect
                raw.parse_status = "failed"
                raw.parse_error = f"{type(error).__name__}: {error}"[:1000]
                failed += 1
                logger.warning(
                    "capture.parse_failed",
                    extra={"endpoint_key": capture.endpoint_key, "raw_response_id": raw.id},
                )
                item_results.append(
                    CaptureItemResult(
                        page_load_id=capture.page_load_id,
                        seq=capture.seq,
                        endpoint_key=capture.endpoint_key,
                        status="failed",
                    )
                )
        finally:
            from app.services.listing_budget import pause_for_listing_cap

            if capture.path in site_config(capture.source).search_response_paths:
                pause_for_listing_cap(session, capture.source)
    session.commit()
    result = CaptureBatchResult(
        received=len(request.captures),
        stored=stored,
        duplicates=duplicates,
        parsed=parsed_count,
        partial=partial,
        failed=failed,
        jobs_created=jobs_created,
        jobs_updated=jobs_updated,
        items=item_results,
    )
    logger.info("capture.ingest_completed", extra=result.model_dump(by_alias=False))
    return result


def reparse_raw_responses(
    session: Session,
    *,
    source: str,
    since: datetime | None = None,
) -> dict[str, int]:
    statement = select(RawResponse).where(
        RawResponse.source == source,
        RawResponse.endpoint_key.in_(("search", "detail")),
    )
    if since is not None:
        statement = statement.where(RawResponse.received_at >= _as_utc(since))
    rows = list(session.scalars(statement.order_by(RawResponse.received_at, RawResponse.id)))
    parsed_count = partial = failed = 0
    for raw in rows:
        try:
            with session.begin_nested():
                parsed = parse_capture(
                    source, raw.endpoint_key, decode_raw_body(raw), _as_utc(raw.received_at)
                )
                applied = apply_parsed_capture(
                    session, source, parsed, _as_utc(raw.received_at), reparse=True
                )
                if parsed.failures or applied.write_failures:
                    _record_raw_item_failures(session, raw, parsed, applied)
            raw.parser_version = parser_version(source)
            outcome_status, parse_error = _classify_apply_outcome(parsed, applied)
            raw.parse_status = outcome_status
            raw.parse_error = parse_error
            if outcome_status == "parsed":
                parsed_count += 1
            elif outcome_status == "partial":
                partial += 1
            else:
                failed += 1
        except Exception as error:  # noqa: BLE001 - batch reparse continues after a bad row
            raw.parser_version = parser_version(source)
            raw.parse_status = "failed"
            raw.parse_error = f"{type(error).__name__}: {error}"[:1000]
            failed += 1
    session.commit()
    return {
        "selected": len(rows),
        "parsed": parsed_count,
        "partial": partial,
        "failed": failed,
    }
