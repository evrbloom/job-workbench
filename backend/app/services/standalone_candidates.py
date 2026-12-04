"""V2-only standalone policy. No legacy queue consumers use this projection."""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import Integer, String, case, func, or_, select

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
from app.services.detail_failure_cooldown import active_failure_cooldowns
from app.services.detail_quality import has_usable_detail
from app.services.job_scope import has_preferred_location, is_non_agency_job
from app.services.job_service import SUMMARY_REFRESH_FIELDS
from app.services.query_relations import ids, json_relation, scalar_jobs, strings
from app.services.search_execution_models import ListCheckpoint
from app.services.title_relevance import TITLE_RELEVANCE_RANK, title_relevance
from app.sources.config import site_config


def aware(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def standalone_candidates(session, source, *, limit=50, exclude=(), target=None, now=None):
    now = aware(now or datetime.now(UTC))
    config = site_config(source)
    timezone = ZoneInfo(config.timezone)
    recent = datetime.combine(
        now.astimezone(timezone).date() - timedelta(days=2), datetime.min.time(), timezone
    ).astimezone(UTC)
    active = now - timedelta(days=config.active_window_days)
    # Two small metadata reads. Decode each Task exactly once, never per observation.
    checkpoints = dict(
        session.execute(
            select(TaskRun.id, TaskRun.checkpoint_json)
            .join(FlowRun)
            .where(
                FlowRun.site == source,
                TaskRun.site == source,
                TaskRun.kind == "list",
                FlowRun.stats_json["schemaVersion"].as_integer() == 2,
            )
        ).all()
    )
    plans = {
        key: ListCheckpoint.model_validate(value).plan
        for key, value in checkpoints.items()
        if value and value.get("schemaVersion") == 2
    }
    qualified = []
    for run_id, task_id, term, city, filters in session.execute(
        select(
            SearchRun.id,
            SearchRun.task_run_id,
            SearchRun.term,
            SearchRun.city_code,
            SearchRun.filters_json,
        ).where(SearchRun.source == source, SearchRun.task_run_id.in_(ids(plans)))
    ):
        plan = plans[task_id]
        priorities = [
            r.priority
            for r in plan.direction_requirements
            if r.priority in config.detail_queue_priorities
        ]
        if (
            priorities
            and plan.identity.source == source
            and term == plan.identity.query
            and city == plan.identity.city_code
            and filters == plan.identity.model_dump(mode="json")["filters"]
        ):
            qualified.append((run_id, term, min({"p0": 0, "p1": 1}[p] for p in priorities)))
    if not qualified:
        return {
            "items": [],
            "pending": 0,
            "dailyPending": 0,
            "backlogPending": 0,
            "unavailable": 0,
            "evaluatedAt": now.astimezone().isoformat(),
        }
    q = json_relation(
        qualified, [("run_id", Integer), ("term", String), ("priority", Integer)], "standalone_runs"
    )
    changed = select(JobSnapshot.id).where(
        JobSnapshot.job_id == Job.id,
        JobSnapshot.captured_at > Job.detail_fetched_at,
        JobSnapshot.captured_at >= recent,
        JobSnapshot.captured_at <= now,
    )
    statement = select(Job).where(
        Job.source == source,
        Job.source_job_id.is_not(None),
        Job.lifecycle_status.not_in(("paused", "closed")),
        Job.last_seen_at <= now,
        Job.first_seen_at <= now,
        Job.auto_jd_excluded_at.is_(None),
        or_(Job.match_band.is_(None), Job.match_band != "excluded"),
        or_(func.job_hunter_has_usable_detail(Job.description) == 0, changed.exists()),
    )
    if config.active_window_days > 0:
        statement = statement.where(Job.last_seen_at >= active)
    if config.detail_queue_job_types:
        statement = statement.where(Job.job_type.in_(config.detail_queue_job_types))
    if target is not None:
        statement = statement.where(Job.source_job_id == target)
    columns = [
        Job.id,
        Job.source_job_id,
        Job.title,
        Job.company,
        Job.city,
        Job.district,
        Job.canonical_url,
        Job.job_type,
        Job.match_band,
        Job.first_seen_at,
        Job.last_seen_at,
        Job.detail_fetched_at,
        Job.source,
        Job.address,
        Job.is_agency,
        Job.subtype,
        Job.exclude_flags_json,
    ]
    jobs = list(scalar_jobs(session, statement, columns, detail=True))
    jobs = [
        job
        for job in jobs
        if is_non_agency_job(job)
        and (not config.detail_queue_eligible_only or has_preferred_location(job))
    ]
    job_ids = {job.id for job in jobs}
    evidence = defaultdict(dict)
    recent_ids = set()
    for job_id, term, priority, in_window in session.execute(
        select(
            SearchObservation.job_id,
            q.c.term,
            func.min(q.c.priority),
            func.max(
                case(
                    ((SearchObservation.seen_at >= recent) & (SearchObservation.seen_at <= now), 1),
                    else_=0,
                )
            ),
        )
        .select_from(q)
        .join(SearchObservation, SearchObservation.run_id == q.c.run_id)
        .where(SearchObservation.job_id.in_(ids(job_ids)), SearchObservation.seen_at <= now)
        .group_by(SearchObservation.job_id, q.c.term)
    ):
        key = term.casefold()
        previous = evidence[job_id].get(key)
        evidence[job_id][key] = (term, min(priority, previous[1]) if previous else priority)
        if in_window:
            recent_ids.add(job_id)
    reasons = {
        job.id: "missing"
        for job in jobs
        if not (
            job.usable_detail
            if hasattr(job, "usable_detail")
            else has_usable_detail(job.description)
        )
    }
    fetched = {
        job.id: job.detail_fetched_at
        for job in jobs
        if job.id not in reasons and job.detail_fetched_at
    }
    for job_id, at, fields in session.execute(
        select(JobSnapshot.job_id, JobSnapshot.captured_at, JobSnapshot.changed_fields).where(
            JobSnapshot.job_id.in_(ids(fetched)),
            JobSnapshot.captured_at >= recent,
            JobSnapshot.captured_at <= now,
        )
    ):
        if aware(at) > aware(fetched[job_id]) and SUMMARY_REFRESH_FIELDS.intersection(fields or []):
            reasons[job_id] = "summary_changed"
    unavailable = set()
    # Use the same namespace/key as the ordinary unavailable guard.
    from app.services.job_service import JD_ANNOTATION_KEY, JD_ANNOTATION_NAMESPACE

    unavailable.update(
        session.scalars(
            select(Annotation.job_id).where(
                Annotation.job_id.in_(ids(job_ids)),
                Annotation.namespace == JD_ANNOTATION_NAMESPACE,
                Annotation.key == JD_ANNOTATION_KEY,
                Annotation.value_json["status"].as_string() == "jd_unavailable",
            )
        )
    )
    unavailable.update(
        session.scalars(
            select(InteractionEvent.job_id)
            .where(
                InteractionEvent.job_id.in_(ids(job_ids)),
                InteractionEvent.event_type == "viewed_detail",
                InteractionEvent.occurred_at >= now - timedelta(hours=24),
                InteractionEvent.occurred_at <= now,
            )
            .group_by(InteractionEvent.job_id)
            .having(func.count() >= 2)
        )
    )
    unavailable.update(active_failure_cooldowns(session, job_ids, now=now))
    scopes = {
        job.id: "daily"
        if job.id in recent_ids
        and (reasons.get(job.id) == "summary_changed" or aware(job.first_seen_at) >= recent)
        else "backlog"
        for job in jobs
    }
    candidates = [job for job in jobs if job.id in evidence and job.id in reasons]
    unavailable_count = sum(job.id in unavailable for job in candidates)
    candidates = [job for job in candidates if job.id not in unavailable]
    bands = {"H": 0, "M": 1, "boundary": 2, None: 3, "unscored": 3, "L": 4}
    title_ranks = {
        title: title_relevance(title, source) for title in {job.title for job in candidates}
    }
    relevance = {job.id: title_ranks[job.title] for job in candidates}
    candidates.sort(
        key=lambda job: (
            bands.get(job.match_band, 3),
            scopes[job.id] != "daily",
            TITLE_RELEVANCE_RANK[relevance[job.id]],
            min(p for _, p in evidence[job.id].values()),
            -len(evidence[job.id]),
            -aware(job.last_seen_at).timestamp(),
            job.id,
        )
    )
    # SQL JSON relation keeps excludes bounded even for historical UI callers.
    excluded = (
        set(
            session.scalars(
                select(Job.source_job_id).where(
                    Job.source == source, Job.source_job_id.in_(strings(exclude))
                )
            )
        )
        if exclude
        else set()
    )
    items = [
        {
            "id": job.id,
            "sourceJobId": job.source_job_id,
            "title": job.title,
            "company": job.company,
            "city": job.city,
            "canonicalUrl": job.canonical_url,
            "reason": reasons[job.id],
            "queueScope": scopes[job.id],
            "matchedTerms": sorted(t for t, _ in evidence[job.id].values()),
            "priorityTier": "p0" if min(p for _, p in evidence[job.id].values()) == 0 else "p1",
            "priorityReasons": {"titleRelevance": relevance[job.id]},
            "matchBand": job.match_band,
        }
        for job in candidates
        if job.source_job_id not in excluded
    ][:limit]
    daily = sum(scopes[job.id] == "daily" for job in candidates)
    return {
        "items": items,
        "pending": len(candidates),
        "dailyPending": daily,
        "backlogPending": len(candidates) - daily,
        "unavailable": unavailable_count,
        "evaluatedAt": now.astimezone().isoformat(),
    }
