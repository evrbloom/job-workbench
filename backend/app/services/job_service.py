from __future__ import annotations

import logging
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import Integer, String, and_, func, inspect, or_, select
from sqlalchemy.orm import Session

from app.models.job import (
    Annotation,
    FlowRun,
    InteractionEvent,
    Job,
    JobSnapshot,
    SearchObservation,
    SearchRun,
    TaskRun,
)
from app.schemas import JobBatchResult, JobInput
from app.services.change_values import capture_job_values, snapshot_change_values
from app.services.dedup import (
    canonicalize_url,
    description_hash,
    job_fingerprint,
    source_job_id_from_url,
)
from app.services.description_parser import split_job_description
from app.services.detail_failure_cooldown import active_failure_cooldowns
from app.services.detail_quality import (
    JD_ANNOTATION_KEY,
    JD_ANNOTATION_NAMESPACE,
    has_usable_detail,
)
from app.services.job_rules import apply_job_rules, load_rules
from app.services.job_scope import has_preferred_location, is_non_agency_job
from app.services.lifecycle import apply_platform_lifecycle
from app.services.location import CITY_DISTRICTS, NormalizedLocation, normalize_location
from app.services.match_score import apply_match_score
from app.services.query_relations import ids, json_relation, scalar_jobs
from app.services.scope import scope_service
from app.services.search_plan import load_search_plan
from app.services.snapshot_policy import substantive_snapshot_fields
from app.services.title_relevance import TITLE_RELEVANCE_RANK, title_relevance
from app.sources.config import site_config

logger = logging.getLogger("job_hunter.services.jobs")

MUTABLE_FIELDS = (
    "title",
    "company",
    "salary_text",
    "salary_min",
    "salary_max",
    "salary_months",
    "city",
    "district",
    "address",
    "experience",
    "education",
    "tags",
    "recruiter_name",
    "description",
    "responsibilities",
    "requirements",
    "company_industry",
    "company_size",
    "benefits",
)


class JobIdentityConflict(Exception):
    """A URL fallback cannot merge two explicit, different stable identities."""

    def __init__(self, source: str, existing: Job, incoming_source_job_id: str):
        super().__init__("Conflicting stable job identity")
        self.detail = {
            "code": "job_identity_conflict",
            "source": source,
            "existingJobId": existing.id,
            "existingSourceJobId": existing.source_job_id,
            "incomingSourceJobId": incoming_source_job_id,
        }


def _find_existing(
    session: Session,
    *,
    source: str,
    source_job_id: str | None,
    canonical_url: str,
    fingerprint: str,
) -> Job | None:
    if source_job_id:
        by_id = session.scalar(
            select(Job).where(Job.source == source, Job.source_job_id == source_job_id)
        )
        if by_id:
            return by_id

    by_url = session.scalar(
        select(Job).where(Job.source == source, Job.canonical_url == canonical_url)
    )
    if by_url:
        if source_job_id and by_url.source_job_id and source_job_id != by_url.source_job_id:
            raise JobIdentityConflict(source, by_url, source_job_id)
        return by_url

    # Fingerprints are a conservative fallback only when a stable source ID is absent.
    if not source_job_id:
        return session.scalar(
            select(Job).where(
                Job.source == source,
                Job.source_job_id.is_(None),
                Job.fingerprint == fingerprint,
            )
        )
    return None


def _payload_values(payload: JobInput, location: NormalizedLocation) -> dict[str, Any]:
    values = payload.model_dump(mode="json", by_alias=False)
    values.update(city=location.city, district=location.district, address=location.address)
    parsed_description = split_job_description(payload.description)
    if parsed_description:
        values["description"] = parsed_description.description
        values["responsibilities"] = payload.responsibilities or parsed_description.responsibilities
        values["requirements"] = payload.requirements or parsed_description.requirements
    # A summary page must never erase richer detail captured previously.
    return {
        field: values[field] for field in MUTABLE_FIELDS if values.get(field) not in (None, "", [])
    }


def _snapshot(
    job: Job,
    raw_json: dict[str, Any],
    captured_at: datetime,
    changed_fields: list[str] | None = None,
    old_values: dict[str, Any] | None = None,
    new_values: dict[str, Any] | None = None,
) -> JobSnapshot:
    return JobSnapshot(
        job=job,
        captured_at=captured_at,
        salary_text=job.salary_text,
        description_hash=description_hash(job.description),
        recruiter_name=job.recruiter_name,
        raw_json=raw_json,
        changed_fields=changed_fields or [],
        old_values_json=old_values or {},
        new_values_json=new_values or {},
    )


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def upsert_jobs(session: Session, payloads: list[JobInput]) -> JobBatchResult:
    logger.info(
        "upsert.started",
        extra={"received": len(payloads), "sources": sorted({job.source for job in payloads})},
    )
    missing_salary_count = sum(1 for payload in payloads if not payload.salary_text)
    if missing_salary_count:
        logger.warning(
            "upsert.salary_missing",
            extra={"missing_salary_count": missing_salary_count, "received": len(payloads)},
        )
    locations = [
        normalize_location(payload.city, payload.district, payload.address) for payload in payloads
    ]
    unknown_location_count = sum(
        1
        for payload, location in zip(payloads, locations, strict=True)
        if (payload.city or payload.district or payload.address) and location.city is None
    )
    if unknown_location_count:
        logger.warning(
            "upsert.location_unknown",
            extra={"unknown_location_count": unknown_location_count, "received": len(payloads)},
        )
    unlisted_city_count = sum(
        1 for location in locations if location.city and location.city not in CITY_DISTRICTS
    )
    if unlisted_city_count:
        logger.debug(
            "upsert.city_unlisted",
            extra={"unlisted_city_count": unlisted_city_count, "received": len(payloads)},
        )
    created = 0
    updated = 0
    unchanged = 0

    for payload, location in zip(payloads, locations, strict=True):
        canonical_url = canonicalize_url(str(payload.url))
        source_job_id = payload.source_job_id or source_job_id_from_url(
            payload.source, canonical_url
        )
        fingerprint = job_fingerprint(
            company=payload.company, title=payload.title, city=location.city
        )
        captured_at = _as_utc(payload.captured_at)
        raw_json = payload.model_dump(mode="json", by_alias=True)
        try:
            existing = _find_existing(
                session,
                source=payload.source,
                source_job_id=source_job_id,
                canonical_url=canonical_url,
                fingerprint=fingerprint,
            )
        except JobIdentityConflict:
            # Earlier items may already have flushed. Reject the whole batch.
            session.rollback()
            raise

        if existing is None:
            values = _payload_values(payload, location)
            job = Job(
                source=payload.source,
                source_job_id=source_job_id,
                canonical_url=canonical_url,
                fingerprint=fingerprint,
                title=payload.title,
                company=payload.company,
                tags=payload.tags,
                benefits=payload.benefits,
                first_seen_at=captured_at,
                last_seen_at=captured_at,
                **{
                    key: value
                    for key, value in values.items()
                    if key not in {"title", "company", "tags", "benefits"}
                },
            )
            session.add(job)
            session.flush()
            apply_job_rules(job)
            apply_match_score(job)
            apply_platform_lifecycle(
                session,
                job,
                observed_at=captured_at,
                appeared_in_search=payload.description is None,
            )
            session.add(_snapshot(job, raw_json, captured_at))
            created += 1
            continue

        existing_last_seen = (
            _as_utc(existing.last_seen_at) if existing.last_seen_at is not None else None
        )
        if existing_last_seen is not None and captured_at < existing_last_seen:
            # Late observations must not regress current entity facts or write misleading diffs.
            existing.first_seen_at = (
                min(_as_utc(existing.first_seen_at), captured_at)
                if existing.first_seen_at is not None
                else captured_at
            )
            existing.capture_count += 1
            unchanged += 1
            continue

        before_values = capture_job_values(existing)
        changed_fields: list[str] = []
        for field, value in _payload_values(payload, location).items():
            if getattr(existing, field) != value:
                setattr(existing, field, value)
                changed_fields.append(field)

        if source_job_id and not existing.source_job_id:
            existing.source_job_id = source_job_id
            changed_fields.append("source_job_id")
        # Only a stable source ID is strong enough to move an existing record
        # to a new canonical URL. A fingerprint fallback may see list-page URLs.
        if source_job_id and existing.canonical_url != canonical_url:
            existing.canonical_url = canonical_url
            changed_fields.append("canonical_url")
        if existing.fingerprint != fingerprint:
            existing.fingerprint = fingerprint
            changed_fields.append("fingerprint")

        existing.capture_count += 1
        if existing.first_seen_at is None:
            existing.first_seen_at = captured_at
        existing.last_seen_at = (
            max(existing_last_seen, captured_at) if existing_last_seen is not None else captured_at
        )
        if apply_job_rules(existing):
            changed_fields.extend(["exclude_flags_json", "flag_evidence_json", "rule_version"])
        apply_match_score(existing)
        if apply_platform_lifecycle(
            session,
            existing,
            observed_at=captured_at,
            appeared_in_search=payload.description is None,
        ):
            changed_fields.extend(["lifecycle_status", "lifecycle_evidence", "lifecycle_note"])
        snapshot_fields = substantive_snapshot_fields(changed_fields)
        if changed_fields:
            old_values, new_values = snapshot_change_values(
                before_values, existing, snapshot_fields
            )
            session.add(
                _snapshot(
                    existing,
                    raw_json,
                    captured_at,
                    snapshot_fields,
                    old_values,
                    new_values,
                )
            )
            updated += 1
        else:
            unchanged += 1

    try:
        session.commit()
    except Exception:
        session.rollback()
        logger.exception("upsert.failed", extra={"received": len(payloads)})
        raise

    total = session.scalar(select(func.count(Job.id))) or 0
    result = JobBatchResult(
        received=len(payloads),
        created=created,
        updated=updated,
        unchanged=unchanged,
        total=total,
    )
    logger.info(
        "upsert.completed",
        extra={"result": result.model_dump(by_alias=False)},
    )
    return result


def list_jobs(
    session: Session,
    *,
    offset: int,
    limit: int,
    query: str | None,
    lifecycle: str | None = None,
    first_seen_week: str | None = None,
) -> tuple[list[Job], int]:
    filters = []
    if query:
        pattern = f"%{query.strip()}%"
        filters.append(or_(Job.title.ilike(pattern), Job.company.ilike(pattern)))
    if lifecycle:
        filters.append(Job.lifecycle_status == lifecycle)
    if first_seen_week:
        filters.append(Job.first_seen_week == first_seen_week)

    count_stmt = select(func.count(Job.id))
    jobs_stmt = select(Job).order_by(Job.last_seen_at.desc(), Job.id.desc())
    if filters:
        count_stmt = count_stmt.where(*filters)
        jobs_stmt = jobs_stmt.where(*filters)

    total = session.scalar(count_stmt) or 0
    items = list(session.scalars(jobs_stmt.offset(offset).limit(limit)))
    return items, total


SUMMARY_REFRESH_FIELDS = {"title", "salary_text", "salary_min", "salary_max"}


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _jd_reasons(
    session: Session,
    jobs: list[Job],
    source: str,
    *,
    change_cutoff: datetime | None = None,
) -> dict[int, str]:
    """Return jobs that need a detail fetch, including configured refreshes."""

    if not jobs:
        return {}
    cutoff = datetime.now(UTC) - timedelta(days=site_config(source).jd_refresh_days)
    reasons: dict[int, str] = {}
    detailed: dict[int, datetime] = {}
    for job in jobs:
        if not (has_usable_detail(job.description) if isinstance(job, Job) else job.usable_detail):
            reasons[job.id] = "missing"
        elif job.detail_fetched_at is not None:
            fetched_at = _aware(job.detail_fetched_at)
            detailed[job.id] = fetched_at
            if fetched_at < cutoff:
                reasons[job.id] = "stale"

    detailed = {job_id: fetched for job_id, fetched in detailed.items() if job_id not in reasons}
    if detailed:
        dirty_fetch_ids = ids(
            {
                job.id
                for job in session.dirty
                if isinstance(job, Job)
                and inspect(job).attrs.detail_fetched_at.history.has_changes()
            }
        )
        snapshot_query = (
            select(JobSnapshot.job_id, JobSnapshot.captured_at, JobSnapshot.changed_fields)
            .join(Job, Job.id == JobSnapshot.job_id)
            .where(
                JobSnapshot.job_id.in_(ids(detailed)),
                or_(
                    JobSnapshot.job_id.in_(dirty_fetch_ids),
                    JobSnapshot.captured_at > Job.detail_fetched_at,
                ),
            )
        )
        # Older snapshots cannot change any queue reason. Apply the same necessary
        # time bounds before decoding their changed_fields JSON.
        snapshot_query = snapshot_query.where(JobSnapshot.captured_at > min(detailed.values()))
        if change_cutoff is not None:
            snapshot_query = snapshot_query.where(JobSnapshot.captured_at >= change_cutoff)
        snapshots = session.execute(snapshot_query)
        for job_id, captured_at, changed_fields in snapshots:
            if (
                job_id not in reasons
                and _aware(captured_at) > detailed[job_id]
                and (change_cutoff is None or _aware(captured_at) >= change_cutoff)
                and SUMMARY_REFRESH_FIELDS.intersection(changed_fields or [])
            ):
                reasons[job_id] = "summary_changed"
    return reasons


def detail_status(
    session: Session, source: str, job_ids: list[str]
) -> tuple[list[str], list[str], dict[str, list[str]]]:
    """Split platform job IDs into those still missing a JD and those that have one."""

    requested = list(dict.fromkeys(job_id for job_id in job_ids if job_id))
    jobs = list(
        session.scalars(select(Job).where(Job.source == source, Job.source_job_id.in_(requested)))
    )
    pending_ids = set(_jd_reasons(session, jobs, source))
    with_detail = {job.source_job_id for job in jobs if job.id not in pending_ids}
    missing = [job_id for job_id in requested if job_id not in with_detail]
    present = [job_id for job_id in requested if job_id in with_detail]
    flags = {
        job.source_job_id: list(job.exclude_flags_json or [])
        for job in jobs
        if job.source_job_id and job.exclude_flags_json
    }
    return missing, present, flags


def page_jobs(
    session: Session, source: str, page_load_id: str
) -> tuple[str | None, list[dict[str, Any]]]:
    """Return the latest passively captured search on one browser page load."""

    run = session.scalar(
        select(SearchRun)
        .where(SearchRun.source == source, SearchRun.page_load_id == page_load_id)
        .order_by(SearchRun.id.desc())
        .limit(1)
    )
    if run is None:
        return None, []
    rows = session.execute(
        select(Job, SearchObservation.rank_abs)
        .join(SearchObservation, SearchObservation.job_id == Job.id)
        .where(SearchObservation.run_id == run.id)
        .order_by(SearchObservation.rank_abs, SearchObservation.id)
    )
    ordered: list[Job] = []
    seen: set[int] = set()
    for job, _rank in rows:
        if job.id not in seen:
            seen.add(job.id)
            ordered.append(job)

    pending = set(_jd_reasons(session, ordered, source))
    items: list[dict[str, Any]] = []
    for job in ordered:
        relevance = title_relevance(job.title, source)
        flags = list(job.exclude_flags_json or [])
        items.append(
            {
                "source_job_id": job.source_job_id,
                "title": job.title,
                "company": job.company,
                "salary_text": job.salary_text,
                "experience": job.experience,
                "canonical_url": job.canonical_url,
                "has_jd": job.id not in pending,
                "p0": relevance == "title_p0",
                "has_ai_signal": relevance != "title_none",
                "exclude_flags": flags,
                "is_agency": job.subtype == "headhunter"
                or bool(job.is_agency)
                or bool(
                    {"outsourcing", "staffing_agency", "outsourcing_suspect"}.intersection(flags)
                ),
            }
        )
    return run.term, items


def jd_pending(
    session: Session,
    source: str,
    terms: list[str] | None,
    limit: int,
    preferred_only: bool = False,
    include_unrelated: bool = False,
    exclude: list[str] | None = None,
    flow_id: int | None = None,
    include_unavailable: bool = False,
    eligible_only: bool = False,
    *,
    _candidate_ids_only: bool = False,
    _observed_scope=None,
) -> tuple[list[dict[str, Any]], int, int, int, int, int, int, int, list[str]]:
    """Build a de-duplicated JD queue from jobs observed for the selected terms."""

    config = site_config(source)
    if flow_id is not None and config.detail_queue_include_unrelated:
        include_unrelated = True
    if eligible_only and not config.detail_queue_eligible_only:
        raise ValueError(f"eligible JD scope is not available for {source}")
    # An automatic Flow queue follows the site's configured scope policy; the
    # extension does not need a site-specific request flag (D-074).
    if flow_id is not None and config.detail_queue_eligible_only:
        eligible_only = True
    from app.services.search_execution import is_v2

    flow = session.get(FlowRun, flow_id) if flow_id is not None else None
    v2_queue = is_v2(flow)
    if _candidate_ids_only and (not v2_queue or limit != 2**31 - 1):
        raise ValueError("candidate ID projection requires an unbounded V2 queue")
    if v2_queue:
        from app.services.search_jd import observed_scope

        matched_terms, v2_recent_ids, plan = (
            _observed_scope if _observed_scope is not None else observed_scope(session, source)
        )
        selected = [entry.term for entry in plan]
    else:
        raw_requested = [term.strip() for term in terms or [] if term.strip()]
        plan = [
            entry
            for entry in load_search_plan()
            if entry.source == source and entry.track == "main"
        ]
        allowed_spellings = {
            spelling.casefold() for entry in plan for spelling in (entry.term, entry.identity_term)
        }
        requested = [term for term in raw_requested if term.casefold() in allowed_spellings]
        eligible_priorities = set(config.detail_queue_priorities)
        selected = (
            requested
            if terms is not None
            else [
                entry.term
                for entry in plan
                if not eligible_only or entry.priority in eligible_priorities
            ]
        )
        selected_keys = {term.casefold() for term in selected}

        observations = (
            select(SearchObservation.job_id, SearchRun.term)
            .join(SearchRun, SearchRun.id == SearchObservation.run_id)
            .where(SearchRun.source == source, SearchRun.term.is_not(None))
        )
        # Drive indexed observations from a materialized small run relation.
        # Planned spellings/order come from the plan/request; the unplanned-site
        # fallback retains its original first-seen traversal.
        if plan:
            metadata = session.execute(
                select(SearchRun.id, SearchRun.term).where(
                    SearchRun.source == source,
                    SearchRun.term.is_not(None),
                )
            ).all()
            qualified = json_relation(
                [list(row) for row in metadata],
                [("run_id", Integer), ("term", String)],
                "manual_queue_runs",
            )
            observations = (
                select(SearchObservation.job_id, qualified.c.term)
                .select_from(qualified)
                .join(SearchObservation, SearchObservation.run_id == qualified.c.run_id)
                .group_by(SearchObservation.job_id, qualified.c.term)
            )
        rows = session.execute(observations)
        matched_terms: dict[int, set[str]] = defaultdict(set)
        available_terms: dict[str, str] = {}
        buffered: list[tuple[int, str]] = []
        for job_id, term in rows:
            normalized = term.strip()
            if not normalized:
                continue
            key = normalized.casefold()
            available_terms.setdefault(key, normalized)
            buffered.append((job_id, normalized))

        # A newly added site may temporarily have no planned terms. Falling back to
        # observed terms keeps its manual queue useful without inventing priorities.
        if not selected_keys and not plan and terms is None:
            selected = list(available_terms.values())
            selected_keys = set(available_terms)
        for job_id, term in buffered:
            if term.casefold() in selected_keys:
                matched_terms[job_id].add(term)

    jobs_statement = select(Job).where(
        Job.id.in_(ids(matched_terms)),
        Job.source_job_id.is_not(None),
        Job.lifecycle_status.not_in(("paused", "closed")),
    )
    daily_carry_start: datetime | None = None
    daily_scope_ids: set[int] = set()
    if flow_id is not None:
        flow = session.get(FlowRun, flow_id)
        valid_flow = bool(
            flow is not None
            and flow.site == source
            and (
                v2_queue
                or flow.flow == "today_collection"
                or (flow.mode == "census" and flow.flow.startswith("weekly_census:"))
            )
        )
        if not valid_flow:
            raise ValueError("invalid JD Flow scope")
        assert flow is not None
        if config.detail_queue_skip_excluded:
            jobs_statement = jobs_statement.where(
                or_(Job.match_band.is_(None), Job.match_band != "excluded")
            )
        if v2_queue:
            from app.services.search_execution_models import RunStats
            from app.services.search_jd import recent_start

            daily_carry_start = recent_start(source)
            daily_scope_ids = v2_recent_ids
            policy = RunStats.model_validate(flow.stats_json).snapshot.jd_policy
            if policy == "none":
                jobs_statement = jobs_statement.where(Job.id.in_([]))
            elif policy == "recent_only":
                jobs_statement = jobs_statement.where(Job.id.in_(ids(daily_scope_ids)))
            if config.active_window_days > 0:
                jobs_statement = jobs_statement.where(
                    Job.last_seen_at
                    >= datetime.now(UTC) - timedelta(days=config.active_window_days)
                )
            elif policy != "recent_only":
                jobs_statement = jobs_statement.where(
                    or_(Job.first_seen_at >= daily_carry_start, Job.detail_fetched_at.is_not(None)),
                    Job.auto_jd_excluded_at.is_(None),
                    Job.id.in_(ids(daily_scope_ids)),
                )
        elif flow.mode in {"daily", "census"}:
            timezone = ZoneInfo(site_config(source).timezone)
            local_day = (
                datetime.now(UTC).astimezone(timezone).date()
                if flow.mode == "census"
                else datetime.fromisoformat(flow.local_date).date()
            )
            carry_start = datetime.combine(
                local_day - timedelta(days=2), datetime.min.time(), tzinfo=timezone
            ).astimezone(UTC)
            daily_carry_start = carry_start
            daily_scope_statement = (
                select(SearchObservation.job_id)
                .join(SearchRun, SearchRun.id == SearchObservation.run_id)
                .join(TaskRun, TaskRun.id == SearchRun.task_run_id)
                .join(FlowRun, FlowRun.id == TaskRun.flow_run_id)
                .where(
                    FlowRun.site == source,
                    or_(
                        and_(
                            FlowRun.flow == "today_collection",
                            FlowRun.mode == "daily",
                            FlowRun.local_date >= (local_day - timedelta(days=2)).isoformat(),
                            FlowRun.local_date <= local_day.isoformat(),
                        ),
                        and_(
                            FlowRun.mode == "census",
                            FlowRun.flow.like("weekly_census:%"),
                            SearchRun.started_at >= carry_start,
                        ),
                    ),
                    (TaskRun.checkpoint_json["track"].as_string().is_(None))
                    | (TaskRun.checkpoint_json["track"].as_string() == "main"),
                )
            )
            daily_scope_ids = set(session.scalars(daily_scope_statement))
            if config.active_window_days > 0:
                backlog_cutoff = datetime.now(UTC) - timedelta(days=config.active_window_days)
                jobs_statement = jobs_statement.where(Job.last_seen_at >= backlog_cutoff)
            else:
                jobs_statement = jobs_statement.where(
                    or_(
                        Job.first_seen_at >= carry_start,
                        Job.detail_fetched_at.is_not(None),
                    ),
                    Job.auto_jd_excluded_at.is_(None),
                    Job.id.in_(daily_scope_statement),
                )
    allowed_job_types = config.detail_queue_job_types
    if allowed_job_types:
        jobs_statement = jobs_statement.where(Job.job_type.in_(allowed_job_types))
    if _candidate_ids_only:
        # Necessary (not sufficient) reason filter; the shared exact policy below
        # still decides membership. Loaded objects bypass this SQL filter so dirty
        # detail/fetch values keep normal ORM query semantics without a GET flush.
        changed = select(JobSnapshot.id).where(
            JobSnapshot.job_id == Job.id,
            JobSnapshot.captured_at > Job.detail_fetched_at,
        )
        if daily_carry_start is not None:
            changed = changed.where(JobSnapshot.captured_at >= daily_carry_start)
        loaded_ids = [
            key[1][0] for key, job in session.identity_map.items() if isinstance(job, Job)
        ]
        jobs_statement = jobs_statement.where(
            or_(
                func.job_hunter_has_usable_detail(Job.description) == 0,
                changed.exists(),
                Job.id.in_(ids(loaded_ids)),
            )
        )
    columns = [
        Job.id,
        Job.source,
        Job.source_job_id,
        Job.title,
        Job.detail_fetched_at,
        Job.first_seen_at,
        Job.last_seen_at,
        Job.is_agency,
        Job.subtype,
        Job.exclude_flags_json,
        Job.city,
        Job.address,
        Job.canonical_url,
        Job.company,
        Job.flag_evidence_json,
    ]
    if _candidate_ids_only and not preferred_only:
        columns = [
            Job.id,
            Job.source,
            Job.source_job_id,
            Job.title,
            Job.detail_fetched_at,
            Job.first_seen_at,
            Job.last_seen_at,
            Job.is_agency,
            Job.subtype,
            Job.exclude_flags_json,
        ]
    jobs = list(scalar_jobs(session, jobs_statement, columns, detail=True))
    if eligible_only:
        jobs = [job for job in jobs if is_non_agency_job(job)]
    if preferred_only:
        jobs = [job for job in jobs if has_preferred_location(job)]
    reasons = _jd_reasons(session, jobs, source, change_cutoff=daily_carry_start)
    queue_scopes: dict[int, str] = {job_id: "daily" for job_id in reasons}
    if flow_id is not None and (v2_queue or flow.mode in {"daily", "census"}):
        # Daily automation only follows newly missing detail or a summary change
        # observed after the last detail fetch. Age alone must not make an
        # unchanged historical job re-enter the automatic queue.
        jobs_by_id = {job.id: job for job in jobs}
        assert daily_carry_start is not None
        if (v2_queue and policy == "recent_only") or flow.mode == "census":
            reasons = {
                job_id: reason
                for job_id, reason in reasons.items()
                if job_id in daily_scope_ids and reason in {"missing", "summary_changed"}
            }
            queue_scopes = {job_id: "daily" for job_id in reasons}
        elif config.active_window_days > 0:
            reasons = {
                job_id: reason
                for job_id, reason in reasons.items()
                if reason in {"missing", "summary_changed"}
            }
            queue_scopes = {
                job_id: (
                    "daily"
                    if job_id in daily_scope_ids
                    and (
                        reason == "summary_changed"
                        or _aware(jobs_by_id[job_id].first_seen_at) >= daily_carry_start
                    )
                    else "backlog"
                )
                for job_id, reason in reasons.items()
            }
        else:
            reasons = {
                job_id: reason
                for job_id, reason in reasons.items()
                if job_id in daily_scope_ids
                and (
                    reason == "summary_changed"
                    or (
                        reason == "missing"
                        and _aware(jobs_by_id[job_id].first_seen_at) >= daily_carry_start
                    )
                )
            }
            queue_scopes = {job_id: "daily" for job_id in reasons}
    pending_job_ids = set(reasons)
    unavailable_ids = (
        set(
            session.scalars(
                select(Annotation.job_id).where(
                    Annotation.job_id.in_(ids(pending_job_ids)),
                    Annotation.namespace == JD_ANNOTATION_NAMESPACE,
                    Annotation.key == JD_ANNOTATION_KEY,
                    Annotation.value_json["status"].as_string() == "jd_unavailable",
                )
            )
        )
        if pending_job_ids
        else set()
    )
    repeated_ids = (
        set(
            session.scalars(
                select(InteractionEvent.job_id)
                .where(
                    InteractionEvent.job_id.in_(ids(pending_job_ids)),
                    InteractionEvent.event_type == "viewed_detail",
                    InteractionEvent.occurred_at >= datetime.now(UTC) - timedelta(hours=24),
                )
                .group_by(InteractionEvent.job_id)
                .having(func.count(InteractionEvent.id) >= 2)
            )
        )
        if pending_job_ids
        else set()
    )
    unavailable_ids.update(job_id for job_id in repeated_ids if job_id is not None)
    unavailable_ids.update(active_failure_cooldowns(session, pending_job_ids))
    plan_tiers = {entry.term.casefold(): entry.tier for entry in plan}
    plan_rank = {
        entry.term.casefold(): {"p0": 0, "p1": 1, "p2": 2, "p3": 3, "spare": 4}.get(
            entry.priority, 9
        )
        for entry in plan
    }
    configured = load_rules().get("priority", {})
    tier_terms = {
        tier: {str(term).casefold() for term in configured.get(f"{tier}_terms", [])}
        for tier in ("p0", "p1", "p2", "p3", "spare")
    }
    tier_rank = {"p0": 0, "p1": 1, "p2": 2, "p3": 3, "spare": 4, "unknown": 5}
    annotations = (
        {}
        if _candidate_ids_only
        else {
            annotation.job_id: annotation.value_json
            for annotation in session.scalars(
                select(Annotation).where(
                    Annotation.job_id.in_(ids(matched_terms)),
                    Annotation.namespace == "career_os",
                    Annotation.key == "priority",
                )
            )
        }
    )
    timezone = ZoneInfo(site_config(source).timezone)
    today = datetime.now(timezone).date()
    week_start = today - timedelta(days=today.weekday())

    def tier_for(job_terms: set[str]) -> str:
        if v2_queue:
            return min(
                (entry.priority for entry in plan if entry.term in job_terms),
                key=lambda value: tier_rank[value],
                default="unknown",
            )
        keys = {term.casefold() for term in job_terms}
        for tier in ("p0", "p1", "p2", "p3", "spare"):
            if keys.intersection(tier_terms[tier]):
                return tier
        if any(plan_tiers.get(key) == "core" for key in keys):
            return "p0"
        return "unknown"

    def priority(job: Job) -> tuple[Any, ...]:
        job_terms = matched_terms[job.id]
        if eligible_only:
            # Best planned priority first (p0 before p1), then more matching terms,
            # then the most recently seen (D-072/D-076).
            best = min((plan_rank.get(term.casefold(), 9) for term in job_terms), default=9)
            return (
                queue_scopes.get(job.id) != "daily",
                # titles that are not obviously related come last (D-080)
                relevance_for(job.title) == "title_none",
                best,
                -len(job_terms),
                -_aware(job.last_seen_at).timestamp(),
                job.id,
            )
        tier = tier_for(job_terms)
        new_this_week = _aware(job.first_seen_at).astimezone(timezone).date() >= week_start
        relevance = relevance_for(job.title)
        preferred_location = has_preferred_location(job)
        external = annotations.get(job.id, {}).get("score")
        return (
            external is None,
            -(float(external) if external is not None else 0),
            TITLE_RELEVANCE_RANK[relevance],
            tier_rank[tier],
            not preferred_location,
            not new_this_week,
            -_aware(job.last_seen_at).timestamp(),
            job.id,
        )

    all_pending_jobs = [job for job in jobs if job.id in reasons]
    unavailable_jobs = [job for job in all_pending_jobs if job.id in unavailable_ids]
    # A Flow is always automatic and may never override this guard. Only the
    # separately exposed history tool can explicitly retry unavailable jobs.
    allow_unavailable = include_unavailable and flow_id is None
    automatic_pending_jobs = [
        job for job in all_pending_jobs if allow_unavailable or job.id not in unavailable_ids
    ]
    relevance_cache = {}

    def relevance_for(title):
        if title not in relevance_cache:
            relevance_cache[title] = title_relevance(title, source)
        return relevance_cache[title]

    related_pending_jobs = (
        list(automatic_pending_jobs)
        if include_unrelated and config.detail_queue_include_unrelated and flow_id is not None
        else [job for job in automatic_pending_jobs if relevance_for(job.title) != "title_none"]
    )
    if include_unrelated and config.detail_queue_include_unrelated and flow_id is not None:
        # the queue now includes the unrelated-title jobs, so its counters must too
        related_pending_jobs = list(automatic_pending_jobs)
    daily_pending = sum(queue_scopes.get(job.id) == "daily" for job in related_pending_jobs)
    backlog_pending = sum(queue_scopes.get(job.id) == "backlog" for job in related_pending_jobs)
    excluded = {value for value in (exclude or []) if value}
    if _candidate_ids_only:
        # Callers consume a set over the unbounded queue: sorting, display
        # evidence and site-wide with-JD totals cannot change membership.
        candidates = automatic_pending_jobs if include_unrelated else related_pending_jobs
        return (
            [{"id": job.id} for job in candidates if job.source_job_id not in excluded],
            len(jobs),
            len(automatic_pending_jobs),
            len(related_pending_jobs),
            daily_pending,
            backlog_pending,
            len(unavailable_jobs),
            0,
            selected,
        )
    pending_jobs = sorted(
        (
            job
            for job in (automatic_pending_jobs if include_unrelated else related_pending_jobs)
            if job.source_job_id not in excluded
        ),
        key=priority,
    )
    items: list[dict[str, Any]] = []
    for job in pending_jobs[:limit]:
        job_terms = sorted(matched_terms[job.id], key=str.casefold)
        tier = tier_for(matched_terms[job.id])
        best_plan_priority = min(
            (
                (
                    plan_rank.get(term.casefold(), 9),
                    next(
                        (
                            entry.priority
                            for entry in plan
                            if entry.term.casefold() == term.casefold()
                        ),
                        "unknown",
                    ),
                )
                for term in matched_terms[job.id]
            ),
            default=(9, "unknown"),
        )[1]
        external = annotations.get(job.id)
        relevance = relevance_for(job.title)
        preferred_location = scope_service.is_exact_primary_or_remote(job)
        items.append(
            {
                "id": job.id,
                "source_job_id": job.source_job_id,
                "title": job.title,
                "company": job.company,
                "city": job.city,
                "canonical_url": job.canonical_url,
                "matched_terms": job_terms,
                "reason": reasons[job.id],
                "queue_scope": queue_scopes.get(job.id, "daily"),
                "core_term": tier == "p0",
                "new_this_week": _aware(job.first_seen_at).astimezone(timezone).date()
                >= week_start,
                "priority_tier": tier,
                "priority_score": external.get("score") if external else None,
                "priority_reasons": {
                    "tier": tier,
                    "queueScope": queue_scopes.get(job.id, "daily"),
                    "bestPlanPriority": best_plan_priority,
                    "matchCount": len(job_terms),
                    "lastSeenAt": _aware(job.last_seen_at).isoformat(),
                    "titleP0": relevance == "title_p0",
                    "titleRelevance": relevance,
                    "preferredLocation": preferred_location,
                    "newThisWeek": _aware(job.first_seen_at).astimezone(timezone).date()
                    >= week_start,
                    "p0MatchCount": len(job_terms),
                    "flags": job.exclude_flags_json,
                    "externalSource": external.get("source") if external else None,
                },
                "exclude_flags": job.exclude_flags_json,
                "flag_evidence": job.flag_evidence_json,
            }
        )
    with_jd = int(
        session.scalar(
            select(func.count(Job.id)).where(
                Job.source == source,
                Job.detail_fetched_at.is_not(None),
            )
        )
        or 0
    )
    return (
        items,
        len(jobs),
        len(automatic_pending_jobs),
        len(related_pending_jobs),
        daily_pending,
        backlog_pending,
        len(unavailable_jobs),
        with_jd,
        selected,
    )
