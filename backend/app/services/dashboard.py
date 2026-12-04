from __future__ import annotations

import csv
import io
import json
import re
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, time, timedelta
from statistics import median
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import Integer, String, func, select
from sqlalchemy.orm import Session

from app.models.job import (
    Annotation,
    InteractionEvent,
    Job,
    JobSnapshot,
    RawResponse,
    SearchObservation,
    SearchRun,
)
from app.services.coverage import COVERAGE_TARGET
from app.services.job_scope import has_job_description
from app.services.match_score import direction_display_name
from app.services.query_relations import ids, json_relation, run_metadata, scalar_jobs
from app.services.scope import scope_service
from app.services.search_filters import normalized_filters
from app.services.search_plan import effective_max_items, load_search_plan, search_plan_lookup
from app.services.search_reporting import frozen_requirements, primary_scope
from app.sources.config import site_config
from app.sources.coverage_policy import experience_label, experience_options
from app.sources.types import SITE_SOURCES

Period = Literal["day", "week", "month"]
PRIORITY_ORDER = {value: index for index, value in enumerate(("p0", "p1", "p2", "p3", "spare"))}


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def period_bounds(source: str, period: Period, anchor: date) -> tuple[datetime, datetime]:
    zone = ZoneInfo(site_config(source).timezone)
    if period == "day":
        start_date = anchor
        end_date = anchor + timedelta(days=1)
    elif period == "week":
        start_date = anchor - timedelta(days=anchor.weekday())
        end_date = start_date + timedelta(days=7)
    else:
        start_date = anchor.replace(day=1)
        end_date = (start_date.replace(day=28) + timedelta(days=4)).replace(day=1)
    return (
        datetime.combine(start_date, time.min, zone).astimezone(UTC),
        datetime.combine(end_date, time.min, zone).astimezone(UTC),
    )


def _snapshot_counts(session, windows):
    if not windows:
        return {}
    start, end = min(w[2] for w in windows), max(w[3] for w in windows)
    snapshots = (
        select(JobSnapshot.job_id, JobSnapshot.captured_at, Job.source)
        .join(Job, Job.id == JobSnapshot.job_id)
        .where(
            JobSnapshot.captured_at >= start,
            JobSnapshot.captured_at < end,
            func.json_array_length(JobSnapshot.changed_fields) > 0,
        )
        .cte("window_snapshots")
        .prefix_with("MATERIALIZED")
    )
    buckets = json_relation(
        [
            (
                key,
                source,
                low.replace(tzinfo=None).isoformat(" "),
                high.replace(tzinfo=None).isoformat(" "),
            )
            for key, source, low, high in windows
        ],
        [("key", Integer), ("source", String), ("start", String), ("end", String)],
        "snapshot_buckets",
    )
    return dict(
        session.execute(
            select(buckets.c.key, func.count(func.distinct(snapshots.c.job_id)))
            .select_from(buckets)
            .join(
                snapshots,
                (snapshots.c.source == buckets.c.source)
                & (snapshots.c.captured_at >= buckets.c.start)
                & (snapshots.c.captured_at < buckets.c.end),
            )
            .group_by(buckets.c.key)
        ).all()
    )


def _period_metrics(
    session: Session, source: str, start: datetime, end: datetime, updated=None
) -> dict[str, Any]:
    pages = (
        session.scalar(
            select(func.count(RawResponse.id)).where(
                RawResponse.source == source,
                RawResponse.endpoint_key == "search",
                RawResponse.received_at >= start,
                RawResponse.received_at < end,
            )
        )
        or 0
    )
    new_jobs = (
        session.scalar(
            select(func.count(Job.id)).where(
                Job.source == source, Job.first_seen_at >= start, Job.first_seen_at < end
            )
        )
        or 0
    )
    updated_jobs = (
        updated
        if updated is not None
        else _snapshot_counts(session, [(0, source, start, end)]).get(0, 0)
    )
    jd_rows = session.execute(
        select(InteractionEvent.origin, func.count(func.distinct(InteractionEvent.job_id)))
        .where(
            InteractionEvent.source == source,
            InteractionEvent.event_type == "completed_jd",
            InteractionEvent.occurred_at >= start,
            InteractionEvent.occurred_at < end,
        )
        .group_by(InteractionEvent.origin)
    ).all()
    observed = (
        session.scalar(
            select(func.count(func.distinct(SearchObservation.job_id)))
            .join(SearchRun, SearchRun.id == SearchObservation.run_id)
            .where(
                SearchRun.source == source,
                SearchObservation.seen_at >= start,
                SearchObservation.seen_at < end,
            )
        )
        or 0
    )
    terms = (
        session.scalar(
            select(func.count(func.distinct(func.lower(func.trim(SearchRun.term))))).where(
                SearchRun.source == source,
                SearchRun.started_at >= start,
                SearchRun.started_at < end,
                SearchRun.term.is_not(None),
            )
        )
        or 0
    )
    jd = {str(origin): int(count) for origin, count in jd_rows}
    return {
        "source": source,
        "listPages": int(pages),
        "newJobs": int(new_jobs),
        "updatedJobs": int(updated_jobs),
        "jdManual": jd.get("user", 0),
        "jdAuto": jd.get("auto", 0),
        "uniqueJobs": int(observed),
        "termsRun": int(terms),
    }


def _trend_anchors(period: Period, anchor: date) -> list[date]:
    count = {"day": 14, "week": 8, "month": 6}[period]
    if period == "day":
        return [anchor - timedelta(days=value) for value in reversed(range(count))]
    if period == "week":
        monday = anchor - timedelta(days=anchor.weekday())
        return [monday - timedelta(weeks=value) for value in reversed(range(count))]
    result: list[date] = []
    current = anchor.replace(day=1)
    for _ in range(count):
        result.append(current)
        current = (current - timedelta(days=1)).replace(day=1)
    return list(reversed(result))


def _bucket_date(source: str, period: Period, value: datetime) -> date:
    local = _aware(value).astimezone(ZoneInfo(site_config(source).timezone)).date()
    if period == "week":
        return local - timedelta(days=local.weekday())
    if period == "month":
        return local.replace(day=1)
    return local


def _trend_metrics(
    session: Session, period: Period, anchors: list[date], sources: tuple[str, ...], changed=None
) -> list[dict[str, Any]]:
    result = [{"label": anchor.isoformat(), "sites": []} for anchor in anchors]
    if changed is None:
        changed = _snapshot_counts(
            session,
            [
                (
                    index * len(sources) + source_index,
                    source,
                    *period_bounds(source, period, anchor),
                )
                for index, anchor in enumerate(anchors)
                for source_index, source in enumerate(sources)
            ],
        )
    for source_index, source in enumerate(sources):
        # Boundaries are real ZoneInfo local days/weeks/months, represented as
        # SQLite UTC text (same encoding as SQLAlchemy DateTime).
        boundaries = []
        for index, anchor in enumerate(anchors):
            start, end = period_bounds(source, period, anchor)
            boundaries.append(
                (
                    index,
                    start.replace(tzinfo=None).isoformat(" "),
                    end.replace(tzinfo=None).isoformat(" "),
                )
            )
        buckets = json_relation(
            boundaries, [("bucket", Integer), ("start", String), ("end", String)], "trend_buckets"
        )
        metrics = [
            {
                "source": source,
                **dict.fromkeys(
                    (
                        "listPages",
                        "newJobs",
                        "updatedJobs",
                        "jdManual",
                        "jdAuto",
                        "uniqueJobs",
                        "termsRun",
                    ),
                    0,
                ),
            }
            for _ in anchors
        ]

        def counts(model, timestamp, expression, *criteria, buckets=buckets):
            return session.execute(
                select(buckets.c.bucket, expression)
                .select_from(buckets)
                .join(model, (timestamp >= buckets.c.start) & (timestamp < buckets.c.end))
                .where(*criteria)
                .group_by(buckets.c.bucket)
            )

        for index, value in counts(
            RawResponse,
            RawResponse.received_at,
            func.count(),
            RawResponse.source == source,
            RawResponse.endpoint_key == "search",
        ):
            metrics[index]["listPages"] = value
        for index, value in counts(Job, Job.first_seen_at, func.count(), Job.source == source):
            metrics[index]["newJobs"] = value
        for index, item in enumerate(metrics):
            item["updatedJobs"] = changed.get(index * len(sources) + source_index, 0)
        for origin, field in ((True, "jdAuto"), (False, "jdManual")):
            condition = (
                InteractionEvent.origin == "auto" if origin else InteractionEvent.origin != "auto"
            )
            for index, value in counts(
                InteractionEvent,
                InteractionEvent.occurred_at,
                func.count(func.distinct(InteractionEvent.job_id)),
                InteractionEvent.source == source,
                InteractionEvent.event_type == "completed_jd",
                InteractionEvent.job_id != 0,
                condition,
            ):
                metrics[index][field] = value
        for index, value in session.execute(
            select(buckets.c.bucket, func.count(func.distinct(SearchObservation.job_id)))
            .select_from(buckets)
            .join(
                SearchObservation,
                (SearchObservation.seen_at >= buckets.c.start)
                & (SearchObservation.seen_at < buckets.c.end),
            )
            .join(SearchRun, SearchRun.id == SearchObservation.run_id)
            .where(SearchRun.source == source)
            .group_by(buckets.c.bucket)
        ):
            metrics[index]["uniqueJobs"] = value
        # Preserve Python Unicode casefold for distinct term spellings.
        for index, terms in counts(
            SearchRun,
            SearchRun.started_at,
            func.json_group_array(func.distinct(SearchRun.term)),
            SearchRun.source == source,
            SearchRun.term.is_not(None),
        ):
            metrics[index]["termsRun"] = len(
                {term.strip().casefold() for term in json.loads(terms)}
            )
        for index, item in enumerate(metrics):
            result[index]["sites"].append(item)
    return result


def dashboard_progress(
    session: Session,
    *,
    period: Period,
    anchor: date,
    priority: str | None = None,
) -> dict[str, Any]:
    sites = []
    sources = tuple(source for source in SITE_SOURCES if site_config(source).enabled)
    anchors = _trend_anchors(period, anchor)
    offset = len(sources)
    changed = _snapshot_counts(
        session,
        [
            (index, source, *period_bounds(source, period, anchor))
            for index, source in enumerate(sources)
        ]
        + [
            (offset + index * offset + source_index, source, *period_bounds(source, period, day))
            for index, day in enumerate(anchors)
            for source_index, source in enumerate(sources)
        ],
    )
    for index, source in enumerate(sources):
        start, end = period_bounds(source, period, anchor)
        metrics = _period_metrics(session, source, start, end, changed.get(index, 0))
        metrics["automationEnabled"] = site_config(source).automation_enabled
        sites.append(metrics)

    trend = _trend_metrics(
        session,
        period,
        anchors,
        sources,
        {key - offset: value for key, value in changed.items() if key >= offset},
    )

    plan = load_search_plan()
    since = datetime.now(UTC) - timedelta(days=14)
    plan_index = search_plan_lookup(plan)
    grouped_runs: dict[tuple[str, str], list[SearchRun]] = defaultdict(list)
    recent_runs = list(
        session.scalars(
            select(SearchRun).where(
                SearchRun.started_at >= since,
                SearchRun.status != "superseded",
                SearchRun.term.is_not(None),
            )
        )
    )
    for run in recent_runs:
        if not primary_scope(run):
            continue
        observed_key = (run.source, run.term.strip().casefold())  # type: ignore[union-attr]
        entry = plan_index.get(observed_key)
        if entry is not None:
            grouped_runs[entry.key].append(run)
    run_job_ids: dict[int, set[int]] = defaultdict(set)
    # Only planned primary scopes contribute to any displayed plan row. Avoid
    # loading observations/JD quality for runs discarded by that same projection.
    complete_run_ids = [
        run.id for runs in grouped_runs.values() for run in runs if run.status == "complete"
    ]
    if complete_run_ids:
        for run_id, job_ids in session.execute(
            select(
                SearchObservation.run_id,
                func.json_group_array(func.distinct(SearchObservation.job_id)),
            )
            .where(SearchObservation.run_id.in_(ids(complete_run_ids)))
            .group_by(SearchObservation.run_id)
        ):
            run_job_ids[run_id].update(json.loads(job_ids))
    all_observed_ids = set().union(*run_job_ids.values()) if run_job_ids else set()
    with_jd_ids = set()
    if all_observed_ids:
        for job_id, usable in session.execute(
            select(Job.id, func.job_hunter_has_usable_detail(Job.description)).where(
                Job.id.in_(ids(all_observed_ids))
            )
        ):
            if usable:
                with_jd_ids.add(job_id)

    plan_rows = []
    for entry in plan:
        if priority and entry.priority != priority:
            continue
        runs = grouped_runs.get(entry.key, [])
        base_runs = [run for run in runs if not normalized_filters(entry.source, run.filters_json)]
        platform_total = max((run.res_count or 0 for run in base_runs), default=0) or None
        complete_runs = [run for run in runs if run.status == "complete"]
        job_ids = (
            set().union(*(run_job_ids[run.id] for run in complete_runs)) if complete_runs else set()
        )
        # Search totals are a point-in-time estimate (and some sites expose a
        # hard cap), while the collected set is the de-duplicated union of the
        # recent completed base/slice runs.  A changing result set can therefore
        # contain more unique jobs than the last displayed total.  Coverage is
        # a bounded progress ratio; keep the actual unique count separately.
        cap = site_config(entry.source).search_cap
        target_items = effective_max_items(
            entry,
            search_cap=cap,
            platform_total=platform_total,
        )
        denominator = target_items or platform_total
        coverage_ratio = min(len(job_ids) / denominator, 1.0) if denominator else None
        base_truncated = any(run.truncated for run in base_runs)
        cap_hit = bool(platform_total and cap > 0 and platform_total >= cap)
        experience_done: set[str] = set()
        filter_groups: dict[str, list[SearchRun]] = defaultdict(list)
        for run in runs:
            filters = normalized_filters(entry.source, run.filters_json)
            if filters:
                filter_groups[str(sorted(filters.items()))].append(run)
        for slice_runs in filter_groups.values():
            completed = [run for run in slice_runs if run.status == "complete"]
            if not completed or any(run.truncated for run in slice_runs):
                continue
            filters = normalized_filters(entry.source, slice_runs[0].filters_json)
            slice_ids = set().union(*(run_job_ids[run.id] for run in completed))
            label = experience_label(entry.source, filters, session, slice_ids)
            if label:
                experience_done.add(label)
        options = experience_options(entry.source)
        slices_complete = bool(options) and all(option in experience_done for option in options)
        complete = (
            coverage_ratio is not None and coverage_ratio >= COVERAGE_TARGET
            if target_items is not None
            else slices_complete
            if cap > 0 and platform_total == cap
            else coverage_ratio is not None and coverage_ratio >= COVERAGE_TARGET
        )
        needs_split = target_items is None and bool(base_truncated or cap_hit) and not complete
        if complete:
            status = "complete"
        elif needs_split:
            status = "needs_split"
        elif platform_total is None:
            status = "not_started"
        else:
            status = "partial"
        latest = max((run.started_at for run in runs), default=None)
        plan_rows.append(
            {
                "source": entry.source,
                "term": entry.identity_term,
                "searchTerm": entry.term,
                "priority": entry.priority,
                "tier": entry.tier,
                "automated": entry.automated,
                "track": entry.track,
                "probe": entry.probe,
                "takeRatio": entry.take_ratio,
                "automationEnabled": site_config(entry.source).automation_enabled,
                "platformTotal": platform_total,
                "collected": len(job_ids),
                "coverage": coverage_ratio,
                "withJd": len(job_ids & with_jd_ids),
                "jdCoverage": (len(job_ids & with_jd_ids) / len(job_ids) if job_ids else None),
                "lastCollectedAt": _aware(latest).isoformat() if latest else None,
                "status": status,
            }
        )
    plan_rows.sort(
        key=lambda row: (
            row["track"] == "remote_backup",
            PRIORITY_ORDER[row["priority"]],
            row["term"],
            row["source"],
        )
    )
    return {
        "period": period,
        "anchor": anchor.isoformat(),
        "sites": sites,
        "trend": trend,
        "plan": plan_rows,
    }


def _plan_matches(
    session: Session, cutoff: datetime | None, job_ids=None
) -> dict[int, dict[str, Any]]:
    plan = search_plan_lookup()
    checkpoints = {}
    metadata = []
    requirements_by_index = []
    for run, task, _flow in run_metadata(session):
        if run.term is None:
            continue
        if task and task.id not in checkpoints:
            checkpoints[task.id] = frozen_requirements(task)
        requirements = checkpoints.get(task.id) if task else None
        entry = plan.get((run.source, run.term.strip().casefold()))
        if requirements is None and (entry is None or not primary_scope(run)):
            continue
        terms = (
            {r.canonical_term for r in requirements}
            if requirements is not None
            else {entry.identity_term}
        )
        priorities = (
            {r.priority for r in requirements} if requirements is not None else {entry.priority}
        )
        # Shared scopes collapse all attempts before touching observations.
        key = (tuple(sorted(terms)), tuple(sorted(priorities)))
        if key not in requirements_by_index:
            requirements_by_index.append(key)
        metadata.append((run.id, requirements_by_index.index(key)))
    qualified = json_relation(metadata, [("run_id", Integer), ("scope", Integer)], "report_runs")
    statement = (
        select(SearchObservation.job_id, qualified.c.scope, func.max(SearchObservation.seen_at))
        .select_from(qualified)
        .join(SearchObservation, SearchObservation.run_id == qualified.c.run_id)
    )
    if cutoff is not None:
        statement = statement.where(SearchObservation.seen_at >= cutoff)
    if job_ids is not None:
        statement = statement.where(SearchObservation.job_id.in_(ids(job_ids)))
    matches = {}
    for job_id, scope, seen_at in session.execute(
        statement.group_by(SearchObservation.job_id, qualified.c.scope)
    ):
        terms, priorities = requirements_by_index[scope]
        item = matches.setdefault(
            job_id, {"terms": set(), "priorities": set(), "lastSeen": seen_at}
        )
        item["terms"].update(terms)
        item["priorities"].update(priorities)
        if _aware(seen_at) > _aware(item["lastSeen"]):
            item["lastSeen"] = seen_at
    return matches


def _experience_range(text: str | None) -> tuple[int, int | None]:
    if not text or any(token in text for token in ("不限", "应届", "在校")):
        return 0, None
    numbers = [int(value) for value in re.findall(r"\d+", text)]
    if not numbers:
        return 0, None
    return (numbers[0], numbers[1] if len(numbers) > 1 else numbers[0])


def _job_matches_filters(
    job: Job,
    *,
    q: str | None,
    source: str | None,
    priority: str | None,
    match: dict[str, Any],
    has_jd: bool | None,
    outsourcing: str | None,
    new_this_week: bool,
    location: str | None,
    experience_min: int | None,
    experience_max: int | None,
    salary_min: float | None,
    salary_max: float | None,
    band: str | None,
) -> bool:
    if source and job.source != source:
        return False
    if priority and priority not in match["priorities"]:
        return False
    if band and job.match_band != band:
        return False
    if has_jd is not None and has_job_description(job) != has_jd:
        return False
    flags = set(job.exclude_flags_json or [])
    if outsourcing == "none" and flags & {"outsourcing", "staffing_agency", "outsourcing_suspect"}:
        return False
    if outsourcing == "confirmed" and not flags & {"outsourcing", "staffing_agency"}:
        return False
    if outsourcing == "suspected" and "outsourcing_suspect" not in flags:
        return False
    if new_this_week:
        monday = datetime.now().astimezone().date() - timedelta(
            days=datetime.now().astimezone().weekday()
        )
        if _aware(job.first_seen_at).astimezone().date() < monday:
            return False
    if q:
        haystack = "\n".join(
            value for value in (job.title, job.company, job.description) if value
        ).casefold()
        if q.strip().casefold() not in haystack:
            return False
    if location and not scope_service.matches_location(job, location):
        return False
    exp_low, exp_high = _experience_range(job.experience)
    if experience_min is not None and exp_high is not None and exp_high < experience_min:
        return False
    if experience_max is not None and exp_low > experience_max:
        return False
    if salary_min is not None and job.salary_max is not None and job.salary_max < salary_min:
        return False
    return not (
        salary_max is not None and job.salary_min is not None and job.salary_min > salary_max
    )


def query_current_jobs(
    session: Session,
    *,
    view: Literal["all", "plan"] = "plan",
    days: int = 14,
    page: int = 1,
    limit: int = 50,
    q: str | None = None,
    source: str | None = None,
    priority: str | None = None,
    has_jd: bool | None = None,
    outsourcing: str | None = None,
    new_this_week: bool = False,
    location: str | None = None,
    experience_min: int | None = None,
    experience_max: int | None = None,
    salary_min: float | None = None,
    salary_max: float | None = None,
    band: str | None = None,
    _analytics: bool = False,
) -> dict[str, Any]:
    if view not in {"all", "plan"}:
        raise ValueError("view must be all or plan")
    cutoff = datetime.now(UTC) - timedelta(days=days)
    matches = _plan_matches(session, cutoff)
    statement = select(Job).where(Job.lifecycle_status == "active")
    if view == "plan":
        statement = statement.where(Job.id.in_(ids(matches)))
    else:
        statement = statement.where(Job.last_seen_at >= cutoff)
    if source:
        statement = statement.where(Job.source == source)
    columns = [
        Job.id,
        Job.source,
        Job.title,
        Job.company,
        Job.first_seen_at,
        Job.last_seen_at,
        Job.match_band,
        Job.exclude_flags_json,
        Job.experience,
        Job.salary_min,
        Job.salary_max,
    ]
    if q or location:
        columns.extend([Job.description, Job.city, Job.district])
    jobs = list(scalar_jobs(session, statement, columns, detail=has_jd is not None))
    for job in jobs:
        # Batch-only jobs have no planned observation. Never invent one to make
        # them visible; priority filters must still require a real plan match.
        matches.setdefault(job.id, {"terms": set(), "priorities": set()})
    jobs = [
        job
        for job in jobs
        if _job_matches_filters(
            job,
            q=q,
            source=source,
            priority=priority,
            match=matches[job.id],
            has_jd=has_jd,
            outsourcing=outsourcing,
            new_this_week=new_this_week,
            location=location,
            experience_min=experience_min,
            experience_max=experience_max,
            salary_min=salary_min,
            salary_max=salary_max,
            band=band,
        )
    ]
    annotations = (
        {
            row.job_id: row.value_json
            for row in session.scalars(
                select(Annotation).where(
                    Annotation.job_id.in_(ids(job.id for job in jobs)),
                    Annotation.namespace == "career_os",
                    Annotation.key == "priority",
                )
            )
        }
        if jobs
        else {}
    )
    jobs.sort(
        key=lambda job: (
            -(float(annotations.get(job.id, {}).get("score", -1))),
            min(
                (PRIORITY_ORDER[value] for value in matches[job.id]["priorities"]),
                default=len(PRIORITY_ORDER),
            ),
            -_aware(job.last_seen_at).timestamp(),
            job.id,
        )
    )
    total = len(jobs)
    selected = jobs[(page - 1) * limit : page * limit]
    if _analytics:
        return {
            "items": [
                {
                    "company": job.company,
                    "experience": job.experience,
                    "salaryMin": job.salary_min,
                    "salaryMax": job.salary_max,
                    "excludeFlags": job.exclude_flags_json,
                    "matchedTerms": sorted(matches[job.id]["terms"]),
                    "priorities": sorted(
                        matches[job.id]["priorities"], key=PRIORITY_ORDER.__getitem__
                    ),
                }
                for job in selected
            ]
        }
    loaded = {
        job.id: job
        for job in session.scalars(select(Job).where(Job.id.in_(ids(job.id for job in selected))))
    }
    selected = [loaded[job.id] for job in selected]
    items = []
    for job in selected:
        match = matches[job.id]
        external = annotations.get(job.id)
        items.append(
            {
                "id": job.id,
                "source": job.source,
                "title": job.title,
                "company": job.company,
                "salaryText": job.salary_text,
                "salaryMin": job.salary_min,
                "salaryMax": job.salary_max,
                "city": job.city,
                "district": job.district,
                "experience": job.experience,
                "firstSeenAt": _aware(job.first_seen_at).isoformat(),
                "lastSeenAt": _aware(job.last_seen_at).isoformat(),
                "matchedTerms": sorted(match["terms"]),
                "priorities": sorted(match["priorities"], key=PRIORITY_ORDER.__getitem__),
                "excludeFlags": job.exclude_flags_json,
                "hasJd": has_job_description(job),
                "description": job.description,
                "responsibilities": job.responsibilities,
                "requirements": job.requirements,
                "canonicalUrl": job.canonical_url,
                "externalScore": external.get("score") if external else None,
                "externalProvider": external.get("provider") if external else None,
                "matchBand": job.match_band,
                "matchDirection": job.match_direction,
                "matchDirectionLabel": direction_display_name(job.match_direction),
                "matchScore": job.match_score,
                "matchReasons": [
                    {
                        "code": reason.get("code"),
                        "message": reason.get("message"),
                        "terms": reason.get("terms", []),
                        "field": reason.get("field"),
                        "section": reason.get("section"),
                        "paragraphIndex": reason.get("paragraph_index"),
                    }
                    for reason in (job.match_reasons_json or [])
                ]
                if job.match_reasons_json is not None
                else None,
                "matchRuleVersion": job.match_rule_version,
                "ruleVersion": job.rule_version,
            }
        )
    return {
        "items": items,
        "total": total,
        "page": page,
        "limit": limit,
        "days": days,
        "view": view,
    }


def jobs_csv(result: dict[str, Any]) -> str:
    def safe(value: Any) -> Any:
        # Excel treats these prefixes as formulas even in quoted CSV fields.
        if isinstance(value, str) and value.startswith(("=", "+", "-", "@")):
            return "'" + value
        return value

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "站点",
            "职位",
            "公司",
            "匹配档",
            "方向",
            "分数",
            "薪资",
            "城市",
            "经验",
            "计划词",
            "层级",
            "首次出现",
            "最近出现",
            "详情链接",
            "岗位ID",
            "分类规则版本",
            "匹配规则版本",
            "匹配解释",
        ]
    )
    for item in result["items"]:
        writer.writerow(
            [
                safe(value)
                for value in [
                    item["source"],
                    item["title"],
                    item["company"],
                    item.get("matchBand"),
                    item.get("matchDirectionLabel", item.get("matchDirection")),
                    item.get("matchScore"),
                    item["salaryText"],
                    item["city"],
                    item["experience"],
                    ";".join(item["matchedTerms"]),
                    ";".join(item["priorities"]),
                    item["firstSeenAt"],
                    item["lastSeenAt"],
                    item["canonicalUrl"],
                    item["id"],
                    item.get("ruleVersion"),
                    item.get("matchRuleVersion"),
                    json.dumps(item.get("matchReasons"), ensure_ascii=False, separators=(",", ":")),
                ]
            ]
        )
    return "\ufeff" + output.getvalue()


def lifecycle_dashboard(
    session: Session,
    *,
    days: int = 30,
    source: str | None = None,
    priority: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    cutoff = datetime.now(UTC) - timedelta(days=days)
    statement = select(Job).where(
        Job.lifecycle_status.in_(("paused", "closed", "suspected_closed")),
        Job.lifecycle_changed_at >= cutoff,
    )
    if source:
        statement = statement.where(Job.source == source)
    if status:
        statement = statement.where(Job.lifecycle_status == status)
    columns = [
        Job.id,
        Job.source,
        Job.title,
        Job.company,
        Job.salary_text,
        Job.first_seen_at,
        Job.closed_at,
        Job.lifecycle_changed_at,
        Job.lifecycle_status,
        Job.lifecycle_note,
        Job.lifecycle_evidence,
        Job.canonical_url,
    ]
    jobs = list(scalar_jobs(session, statement, columns))
    matches = _plan_matches(session, None, [job.id for job in jobs]) if jobs else {}
    jobs = [job for job in jobs if job.id in matches]
    if priority:
        jobs = [job for job in jobs if priority in matches[job.id]["priorities"]]
    items = []
    grouped: dict[tuple[str, str], list[int]] = defaultdict(list)
    for job in jobs:
        top_priority = min(matches[job.id]["priorities"], key=PRIORITY_ORDER.__getitem__)
        end = job.closed_at or job.lifecycle_changed_at or datetime.now(UTC)
        active_days = max(0, (_aware(end) - _aware(job.first_seen_at)).days)
        grouped[(job.source, top_priority)].append(active_days)
        items.append(
            {
                "id": job.id,
                "source": job.source,
                "title": job.title,
                "company": job.company,
                "salaryText": job.salary_text,
                "priority": top_priority,
                "firstSeenAt": _aware(job.first_seen_at).isoformat(),
                "closedAt": _aware(end).isoformat(),
                "activeDays": active_days,
                "status": job.lifecycle_status,
                "note": job.lifecycle_note,
                "evidence": job.lifecycle_evidence,
                "canonicalUrl": job.canonical_url,
            }
        )
    items.sort(key=lambda item: item["closedAt"], reverse=True)
    stats = []
    for (site, tier), values in sorted(grouped.items()):
        ordered = sorted(values)
        stats.append(
            {
                "source": site,
                "priority": tier,
                "count": len(values),
                "medianDays": median(values),
                "q1Days": ordered[(len(ordered) - 1) // 4],
                "q3Days": ordered[(3 * (len(ordered) - 1)) // 4],
            }
        )
    return {"items": items, "total": len(items), "stats": stats, "days": days}


def descriptive_analytics(session: Session, *, days: int = 14) -> dict[str, Any]:
    data = query_current_jobs(session, days=days, page=1, limit=100_000, _analytics=True)
    items = data["items"]
    companies = Counter(item["company"] for item in items)
    experience = Counter(item["experience"] or "未知" for item in items)
    priorities = Counter(priority for item in items for priority in item["priorities"][:1])
    salary_values = [
        (item["salaryMin"] + item["salaryMax"]) / 2
        for item in items
        if item["salaryMin"] is not None and item["salaryMax"] is not None
    ]
    term_salaries: dict[str, list[float]] = defaultdict(list)
    term_experience: dict[str, Counter[str]] = defaultdict(Counter)
    term_counts: Counter[str] = Counter()
    for item in items:
        midpoint = (
            (item["salaryMin"] + item["salaryMax"]) / 2
            if item["salaryMin"] is not None and item["salaryMax"] is not None
            else None
        )
        for term in item["matchedTerms"]:
            term_counts[term] += 1
            term_experience[term][item["experience"] or "未知"] += 1
            if midpoint is not None:
                term_salaries[term].append(midpoint)
    flagged = sum(bool(item["excludeFlags"]) for item in items)
    return {
        "days": days,
        "total": len(items),
        "salary": {
            "count": len(salary_values),
            "medianK": median(salary_values) if salary_values else None,
        },
        "experience": [{"label": key, "count": value} for key, value in experience.most_common()],
        "companies": [{"name": key, "count": value} for key, value in companies.most_common(20)],
        "terms": [
            {
                "term": term,
                "count": count,
                "salaryMedianK": median(term_salaries[term]) if term_salaries[term] else None,
                "topExperience": term_experience[term].most_common(1)[0][0],
            }
            for term, count in term_counts.most_common()
        ],
        "priorities": [
            {"priority": key, "count": value}
            for key, value in sorted(priorities.items(), key=lambda item: PRIORITY_ORDER[item[0]])
        ],
        "outsourcingRatio": flagged / len(items) if items else 0,
    }
