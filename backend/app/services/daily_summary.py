from __future__ import annotations

import json
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import Integer, func, select
from sqlalchemy.orm import Session

from app.config_bundle import config_bundle
from app.models.job import FlowRun, Job, JobLifecycleEvent, SearchObservation, SearchRun, TaskRun
from app.services.dashboard import period_bounds
from app.services.job_scope import (
    has_job_description,
    is_non_agency_job,
)
from app.services.query_relations import ids, json_relation, scalar_jobs
from app.services.scope import scope_service
from app.services.search_plan import SearchPlanEntry, load_search_plan, search_plan_lookup
from app.sources.config import site_config
from app.sources.types import SITE_SOURCES

DAILY_CLASSES = ("class_1", "class_2")
INACTIVE_STATUSES = {"paused", "suspected_closed", "closed"}
COVERED_TASK_STATUSES = {"completed", "skipped", "needs_split"}


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _empty_counts() -> dict[str, int]:
    return {category: 0 for category in DAILY_CLASSES}


def _add_counts(*items: dict[str, int]) -> dict[str, int]:
    return {category: sum(item[category] for item in items) for category in DAILY_CLASSES}


def _subtract_counts(left: dict[str, int], right: dict[str, int]) -> dict[str, int]:
    return {category: left[category] - right[category] for category in DAILY_CLASSES}


def _matched_entries(session: Session) -> dict[int, set[SearchPlanEntry]]:
    planned = search_plan_lookup()
    entries = []
    metadata = []
    for run_id, source, term in session.execute(
        select(SearchRun.id, SearchRun.source, SearchRun.term).where(SearchRun.term.is_not(None))
    ):
        entry = planned.get((source, term.strip().casefold()))
        if entry is not None:
            if entry not in entries:
                entries.append(entry)
            metadata.append((run_id, entries.index(entry)))
    qualified = json_relation(metadata, [("run_id", Integer), ("entry", Integer)], "daily_runs")
    rows = session.execute(
        select(qualified.c.entry, func.json_group_array(func.distinct(SearchObservation.job_id)))
        .select_from(qualified)
        .join(SearchObservation, SearchObservation.run_id == qualified.c.run_id)
        .group_by(qualified.c.entry)
    )
    matches = defaultdict(set)
    for index, job_ids in rows:
        for job_id in json.loads(job_ids):
            matches[job_id].add(entries[index])
    return matches


def _summary_jobs(session, job_ids):
    columns = [
        Job.id,
        Job.source,
        Job.title,
        Job.city,
        Job.address,
        Job.is_agency,
        Job.subtype,
        Job.exclude_flags_json,
        Job.first_seen_at,
        Job.last_seen_at,
        Job.lifecycle_status,
    ]
    return scalar_jobs(session, select(Job).where(Job.id.in_(ids(job_ids))), columns, detail=True)


def _classified_jobs(session: Session, entries=None) -> dict[int, tuple[Job, str]]:
    entries = _matched_entries(session) if entries is None else entries
    if not entries:
        return {}
    result: dict[int, tuple[Job, str]] = {}
    policy = config_bundle().shared_match_scope()
    for job in _summary_jobs(session, entries):
        if not scope_service.is_allowed_location(job, policy) or not is_non_agency_job(job):
            continue
        matched = {entry.priority for entry in entries[job.id] if entry.track == "main"}
        category = "class_1" if "p0" in matched else "class_2" if matched & {"p1", "p2"} else None
        if category:
            result[job.id] = (job, category)
    return result


def _remote_jobs(session: Session, entries=None) -> dict[int, Job]:
    entries = _matched_entries(session) if entries is None else entries
    remote_ids = {
        job_id
        for job_id, matched in entries.items()
        if any(entry.track == "remote_backup" for entry in matched)
    }
    policy = config_bundle().shared_match_scope()
    return {
        job.id: job
        for job in _summary_jobs(session, remote_ids)
        if scope_service.is_allowed_location(job, policy) and is_non_agency_job(job)
    }


def _remote_movement_for_day(
    jobs: dict[int, Job],
    events: list[tuple[int, str, str, datetime]],
    source: str,
    selected_date: date,
) -> dict[str, int]:
    start, end = period_bounds(source, "day", selected_date)
    new = sum(
        job.source == source and start <= _aware(job.first_seen_at) < end for job in jobs.values()
    )
    closed = len(
        {
            job_id
            for job_id, to_status, evidence, occurred_at in events
            if job_id in jobs
            and jobs[job_id].source == source
            and to_status in INACTIVE_STATUSES
            and start <= _aware(occurred_at) < end
            and not (evidence == "absence" and not site_config(source).absence_lifecycle_enabled)
        }
    )
    return {"new": new, "closed": closed, "net_change": new - closed}


def _remote_current_active(
    jobs: dict[int, Job], source: str, reference: datetime
) -> dict[str, int]:
    result = {"total": 0, "with_jd": 0, "missing_jd": 0}
    for job in jobs.values():
        if job.source != source or job.lifecycle_status != "active":
            continue
        window = site_config(source).active_window_days
        if window and _aware(job.last_seen_at) < reference - timedelta(days=window):
            continue
        result["total"] += 1
        result["with_jd" if has_job_description(job) else "missing_jd"] += 1
    return result


def _movement_for_day(
    classified: dict[int, tuple[Job, str]],
    events: list[tuple[int, str, str, datetime]],
    source: str,
    selected_date: date,
) -> dict[str, dict[str, int]]:
    start, end = period_bounds(source, "day", selected_date)
    new_ids = {
        job_id
        for job_id, (job, _category) in classified.items()
        if job.source == source and start <= _aware(job.first_seen_at) < end
    }
    closed_ids = {
        job_id
        for job_id, to_status, evidence, occurred_at in events
        if job_id in classified
        and classified[job_id][0].source == source
        and to_status in INACTIVE_STATUSES
        and start <= _aware(occurred_at) < end
        and not (evidence == "absence" and not site_config(source).absence_lifecycle_enabled)
    }
    new = _empty_counts()
    closed = _empty_counts()
    for job_id in new_ids:
        new[classified[job_id][1]] += 1
    for job_id in closed_ids:
        closed[classified[job_id][1]] += 1
    return {"new": new, "closed": closed, "net_change": _subtract_counts(new, closed)}


def _current_active(
    classified: dict[int, tuple[Job, str]], source: str, reference: datetime
) -> dict[str, dict[str, int]]:
    result = {category: {"total": 0, "with_jd": 0, "missing_jd": 0} for category in DAILY_CLASSES}
    for job, category in classified.values():
        if job.source != source or job.lifecycle_status != "active":
            continue
        window = site_config(source).active_window_days
        if window and _aware(job.last_seen_at) < reference - timedelta(days=window):
            continue
        result[category]["total"] += 1
        result[category]["with_jd" if has_job_description(job) else "missing_jd"] += 1
    return result


def _total_movement(items: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    return {
        metric: _add_counts(*(item[metric] for item in items))
        for metric in ("new", "closed", "net_change")
    }


def _total_active(items: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    return {
        category: {
            metric: sum(item["current_active"][category][metric] for item in items)
            for metric in ("total", "with_jd", "missing_jd")
        }
        for category in DAILY_CLASSES
    }


def _day_over_day(current: dict[str, Any], previous: dict[str, Any]) -> dict[str, dict[str, int]]:
    return {
        metric: _subtract_counts(current[metric], previous[metric])
        for metric in ("new", "closed", "net_change")
    }


def _collection_status(session: Session, source: str, selected_date: date) -> dict[str, Any]:
    from app.services.search_coverage import root_facts
    from app.services.search_execution import is_v2, tasks_for

    start, end = period_bounds(source, "day", selected_date)
    for candidate in session.scalars(
        select(FlowRun).where(FlowRun.site == source).order_by(FlowRun.id.desc())
    ):
        if not is_v2(candidate):
            continue
        tasks = tasks_for(session, candidate)
        observed = session.scalar(
            select(SearchRun.id)
            .where(
                SearchRun.task_run_id.in_(ids(t.id for t in tasks)),
                SearchRun.started_at >= start,
                SearchRun.started_at < end,
            )
            .limit(1)
        )
        active = (
            candidate.status in {"running", "waiting", "paused"}
            and _aware(candidate.started_at) < end
        )
        if not observed and not active:
            continue
        roots = root_facts(tasks, candidate)
        return {
            "source": source,
            "status": candidate.status,
            "completed": candidate.status == "completed",
            "list_completed": candidate.stats_json["metrics"]["listState"] == "ended",
            "covered_terms": sum(r["satisfied"] for r in roots),
            "planned_terms": len(roots),
            "remote_covered_terms": 0,
            "remote_planned_terms": 0,
        }
    flow = session.scalar(
        select(FlowRun)
        .where(
            FlowRun.flow == "today_collection",
            FlowRun.site == source,
            FlowRun.mode == "daily",
            FlowRun.local_date == selected_date.isoformat(),
        )
        .order_by(FlowRun.id.desc())
        .limit(1)
    )
    if flow is None:
        plan_entries = [
            entry
            for entry in load_search_plan()
            if entry.source == source and entry.automated and entry.rotation == "daily_all_sites"
        ]
        planned = {
            entry.identity_term.casefold() for entry in plan_entries if entry.track == "main"
        }
        remote_planned = {
            entry.identity_term.casefold()
            for entry in plan_entries
            if entry.track == "remote_backup"
        }
        return {
            "source": source,
            "status": "not_started",
            "completed": False,
            "list_completed": False,
            "covered_terms": 0,
            "planned_terms": len(planned),
            "remote_covered_terms": 0,
            "remote_planned_terms": len(remote_planned),
        }
    tasks = list(
        session.scalars(
            select(TaskRun).where(TaskRun.flow_run_id == flow.id, TaskRun.kind == "list")
        )
    )
    by_term: dict[str, list[str]] = defaultdict(list)
    for task in tasks:
        if task.term:
            canonical = (task.checkpoint_json or {}).get("canonicalTerm", task.term)
            by_term[str(canonical).strip().casefold()].append(task.status)
    covered = sum(
        bool(statuses) and all(status in COVERED_TASK_STATUSES for status in statuses)
        for statuses in by_term.values()
    )
    remote_terms = {
        (task.checkpoint_json or {}).get("canonicalTerm", task.term).strip().casefold()
        for task in tasks
        if task.term and (task.checkpoint_json or {}).get("track") == "remote_backup"
    }
    remote_covered = sum(
        all(status in COVERED_TASK_STATUSES for status in statuses)
        for term, statuses in by_term.items()
        if term in remote_terms
    )
    main_term_count = len(by_term) - len(remote_terms)
    main_covered = covered - remote_covered
    return {
        "source": source,
        "status": flow.status,
        "completed": flow.status == "completed",
        "list_completed": bool((flow.stats_json or {}).get("listCompletedAt")),
        "covered_terms": main_covered,
        "planned_terms": main_term_count,
        "remote_covered_terms": remote_covered,
        "remote_planned_terms": len(remote_terms),
    }


def daily_summary(session: Session, selected_date: date) -> dict[str, Any]:
    """Build the real-time, descriptive daily dashboard summary (D-070)."""

    sources = tuple(source for source in SITE_SOURCES if site_config(source).enabled)
    entries = _matched_entries(session)
    classified = _classified_jobs(session, entries)
    remote_jobs = _remote_jobs(session, entries)
    events = (
        list(
            session.execute(
                select(
                    JobLifecycleEvent.job_id,
                    JobLifecycleEvent.to_status,
                    JobLifecycleEvent.evidence,
                    JobLifecycleEvent.occurred_at,
                ).where(JobLifecycleEvent.job_id.in_(ids(set(classified) | set(remote_jobs))))
            )
        )
        if classified or remote_jobs
        else []
    )

    previous_date = selected_date - timedelta(days=1)
    reference = min(
        datetime.now(UTC),
        period_bounds(sources[0], "day", selected_date)[1] if sources else datetime.now(UTC),
    )
    sites: list[dict[str, Any]] = []
    previous_sites: list[dict[str, Any]] = []
    for source in sources:
        current = _movement_for_day(classified, events, source, selected_date)
        previous = _movement_for_day(classified, events, source, previous_date)
        remote_current = _remote_movement_for_day(remote_jobs, events, source, selected_date)
        remote_previous = _remote_movement_for_day(remote_jobs, events, source, previous_date)
        sites.append(
            {
                "source": source,
                **current,
                "day_over_day": _day_over_day(current, previous),
                "current_active": _current_active(classified, source, reference),
                "remote_backup": {
                    **remote_current,
                    "day_over_day": {
                        key: remote_current[key] - remote_previous[key]
                        for key in ("new", "closed", "net_change")
                    },
                    "current_active": _remote_current_active(remote_jobs, source, reference),
                },
            }
        )
        previous_sites.append({"source": source, **previous})

    total_movement = _total_movement(sites)
    previous_total = _total_movement(previous_sites)
    total = {
        "source": "total",
        **total_movement,
        "day_over_day": _day_over_day(total_movement, previous_total),
        "current_active": _total_active(sites),
        "remote_backup": {
            **{
                key: sum(item["remote_backup"][key] for item in sites)
                for key in ("new", "closed", "net_change")
            },
            "day_over_day": {
                key: sum(item["remote_backup"]["day_over_day"][key] for item in sites)
                for key in ("new", "closed", "net_change")
            },
            "current_active": {
                key: sum(item["remote_backup"]["current_active"][key] for item in sites)
                for key in ("total", "with_jd", "missing_jd")
            },
        },
    }

    trend = []
    for offset in reversed(range(7)):
        trend_date = selected_date - timedelta(days=offset)
        trend_sites = [
            {"source": source, **_movement_for_day(classified, events, source, trend_date)}
            for source in sources
        ]
        trend.append(
            {
                "date": trend_date,
                "sites": trend_sites,
                "total": {"source": "total", **_total_movement(trend_sites)},
            }
        )

    collection = [_collection_status(session, source, selected_date) for source in sources]
    collection_total = {
        "source": "total",
        "status": (
            "completed"
            if all(item["completed"] for item in collection)
            else "in_progress"
            if any(item["status"] != "not_started" for item in collection)
            else "not_started"
        ),
        "completed": all(item["completed"] for item in collection),
        "list_completed": all(item["list_completed"] for item in collection),
        "covered_terms": sum(item["covered_terms"] for item in collection),
        "planned_terms": sum(item["planned_terms"] for item in collection),
        "remote_covered_terms": sum(item["remote_covered_terms"] for item in collection),
        "remote_planned_terms": sum(item["remote_planned_terms"] for item in collection),
    }
    match_scope = config_bundle().shared_match_scope()
    city_labels = "、".join(city.label for city in match_scope.cities.values())
    return {
        "date": selected_date,
        "sites": sites,
        "total": total,
        "trend": trend,
        "collection": [*collection, collection_total],
        "methodology": [
            f"1 类：命中当前计划 P0 词，且为{city_labels}或{match_scope.remote_label}、非外包/非猎头。",
            "2 类：没有 P0 命中、最高命中 P1/P2，且使用相同地点与岗位性质条件。",
            "远程备选：只按 remote_backup 词单独列示，不计入 1/2 类，也不进入本轮补 JD 范围。",
            "下线：当天生命周期进入暂停、疑似下架或已关闭的岗位；BOSS 不使用前 150 条缺席证据。",
            "当前有效：查询时 lifecycle_status=active；BOSS 不会因缺席而下线，所以只统计近 14 天内列表里仍出现过的岗位；历史数字按当前 search_plan 实时重算。",
        ],
    }
