"""Explicit, idempotent negative settlement from complete comparable V2 roots."""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import Integer, String, case, func, select
from sqlalchemy.orm import Session

from app.models.job import FlowRun, Job, SearchObservation, SearchRun, TaskRun
from app.services.lifecycle import transition_job_lifecycle
from app.services.query_relations import ids, json_relation, run_metadata, strings
from app.services.search_coverage import eligible_traversal_evidence, root_facts
from app.services.search_execution import is_v2, tasks_for
from app.services.search_execution_models import ListCheckpoint, RunStats
from app.services.search_models import digest
from app.sources.config import site_config


def identity_for(run: SearchRun, task: TaskRun | None) -> str | None:
    # Old/ad-hoc runs lack a validated sort/static-parameter snapshot. They may
    # remain visible, but cannot prove a comparable negative search universe.
    if task is None or (task.checkpoint_json or {}).get("schemaVersion") != 2:
        return None
    identity = ListCheckpoint.model_validate(task.checkpoint_json).plan.identity
    if (
        run.source != identity.source
        or run.term != identity.query
        or run.city_code != identity.city_code
    ):
        return None
    return identity.key


def identity_relation(session, source, before=None):
    plans = {}
    metadata = []
    for run, task, _name in run_metadata(session, source):
        if task and task.id not in plans:
            plans[task.id] = (
                ListCheckpoint.model_validate(task.checkpoint_json).plan.identity
                if (task.checkpoint_json or {}).get("schemaVersion") == 2
                else None
            )
        identity = plans.get(task.id) if task else None
        key = (
            identity.key
            if identity
            and run.source == identity.source
            and run.term == identity.query
            and run.city_code == identity.city_code
            else None
        )
        # Include unknown identities: dropping them would manufacture absence.
        metadata.append((run.id, key))
    qualified = json_relation(
        metadata, [("run_id", Integer), ("identity", String)], "identity_runs"
    )
    statement = (
        select(SearchObservation.job_id.label("job_id"), qualified.c.identity)
        .select_from(qualified)
        .join(SearchObservation, SearchObservation.run_id == qualified.c.run_id)
        .where(SearchObservation.is_promoted.is_(False))
    )
    if before is not None:
        statement = statement.where(SearchObservation.seen_at < before)
    return statement.distinct()


def known_identities(session: Session, source: str, before: datetime | None = None):
    keys = defaultdict(set)
    for job_id, key in session.execute(identity_relation(session, source, before)):
        keys[job_id].add(key)
    return keys


def complete_day_evidence(session: Session, source: str, now: datetime, window_days: int):
    timezone = ZoneInfo(site_config(source).timezone)
    today = now.astimezone(timezone).date()
    earliest = today - timedelta(days=max(window_days - 1, 0))
    evidence = []
    groups = []
    all_runs = set()
    for flow in session.scalars(
        select(FlowRun).where(FlowRun.site == source, FlowRun.status == "completed")
    ):
        if not is_v2(flow):
            continue
        roots = [
            r
            for r in root_facts(tasks_for(session, flow), flow)
            if eligible_traversal_evidence(flow, r)
        ]
        entries = [
            (r["checkpoint"].plan.identity.key, r["checkpoint"].progress.search_run_id)
            for r in roots
            if r["checkpoint"].progress.search_run_id
        ]
        groups.append(entries)
        all_runs.update(run_id for _key, run_id in entries)
    # Collapse equal local days in SQL; SQLite datetime modifiers are applied to
    # UTC instants using the configured ZoneInfo offset (including DST boundaries).
    # Distinct timestamps are streamed once and converted by ZoneInfo, so historical
    # offset transitions retain exactly the Python definition.
    times = defaultdict(set)
    for run_id, value in session.execute(
        select(SearchObservation.run_id, SearchObservation.seen_at)
        .where(SearchObservation.run_id.in_(ids(all_runs)))
        .distinct()
    ):
        value = value.replace(tzinfo=UTC) if value.tzinfo is None else value
        day = value.astimezone(timezone).date()
        if earliest <= day <= today:
            times[run_id].add(day.isoformat())
    ends = dict(
        session.execute(
            select(SearchRun.id, SearchRun.ended_at).where(SearchRun.id.in_(ids(all_runs)))
        ).all()
    )
    nonempty = set(
        session.scalars(
            select(SearchObservation.run_id)
            .where(SearchObservation.run_id.in_(ids(all_runs)))
            .distinct()
        )
    )
    for entries in groups:
        root_days = {}
        for key, run_id in entries:
            if run_id not in ends:
                continue
            days = times[run_id]
            if run_id not in nonempty and ends[run_id] is not None:
                value = ends[run_id]
                value = value.replace(tzinfo=UTC) if value.tzinfo is None else value
                day = value.astimezone(timezone).date()
                if earliest <= day <= today:
                    days.add(day.isoformat())
            root_days[key] = days
        evidence.append(root_days)
    return evidence


def complete_days(
    session: Session,
    source: str,
    now: datetime,
    window_days: int,
    job: Job | None = None,
    *,
    evidence=None,
    known_scopes=None,
) -> set[str]:
    known = (
        (known_scopes if known_scopes is not None else known_identities(session, source)).get(
            job.id, set()
        )
        if job
        else None
    )
    evidence = (
        evidence
        if evidence is not None
        else complete_day_evidence(session, source, now, window_days)
    )
    days = set()
    for roots in evidence:
        if known is not None and (not known or None in known or not known <= roots.keys()):
            continue
        for key, observed_days in roots.items():
            if known is None or key in known:
                days.update(observed_days)
    return days


def settle(session: Session, flow: FlowRun):
    if flow.status != "completed":
        return
    stats = RunStats.model_validate(flow.stats_json)
    roots = [
        r
        for r in root_facts(tasks_for(session, flow), flow)
        if eligible_traversal_evidence(flow, r)
    ]
    keys = {r["checkpoint"].plan.identity.key for r in roots}
    unsettled = [
        r
        for r in roots
        if f"lifecycle:{digest(r['checkpoint'].plan.identity.model_dump(mode='json'))}"
        not in stats.settlements
    ]
    if not unsettled:
        return
    historical = identity_relation(session, flow.site, flow.started_at).cte("historical_scopes")
    comparable = (
        select(historical.c.job_id)
        .group_by(historical.c.job_id)
        .having(func.min(case((historical.c.identity.in_(strings(keys)), 1), else_=0)) == 1)
    )
    seen = (
        select(SearchObservation.job_id)
        .join(SearchRun, SearchRun.id == SearchObservation.run_id)
        .join(TaskRun, TaskRun.id == SearchRun.task_run_id)
        .where(TaskRun.flow_run_id == flow.id)
    )
    config = site_config(flow.site)
    now = datetime.now(UTC)
    changed = 0
    window_evidence = None
    known_scopes = None
    for job in session.scalars(
        select(Job).where(
            Job.source == flow.site,
            Job.id.in_(comparable),
            Job.id.not_in(seen),
        )
    ):
        if config.absence_lifecycle_enabled:
            job.missing_streak += 1
            if job.missing_streak >= 2 and job.lifecycle_status == "active":
                changed += transition_job_lifecycle(
                    session,
                    job,
                    "suspected_closed",
                    evidence="absence",
                    note="连续2次同城同条件完整搜索未出现",
                    occurred_at=now,
                )
        elif config.active_window_days > 0:
            if window_evidence is None:
                window_evidence = complete_day_evidence(
                    session, flow.site, now, config.active_window_days
                )
                known_scopes = known_identities(session, flow.site)
            from app.services.stale_window import stale_window_baseline_applied

            last_seen = (
                job.last_seen_at.replace(tzinfo=UTC)
                if job.last_seen_at.tzinfo is None
                else job.last_seen_at
            )
            if (
                last_seen < now - timedelta(days=config.active_window_days)
                and stale_window_baseline_applied(session, flow.site)
                and len(
                    complete_days(
                        session,
                        flow.site,
                        now,
                        config.active_window_days,
                        job,
                        evidence=window_evidence,
                        known_scopes=known_scopes,
                    )
                )
                >= config.stale_window_min_flow_days
                and job.lifecycle_status == "active"
            ):
                changed += transition_job_lifecycle(
                    session,
                    job,
                    "suspected_closed",
                    evidence="stale_window",
                    note="同城可比范围活跃窗口未出现",
                    occurred_at=now,
                )
    settlements = dict(stats.settlements)
    for root in unsettled:
        settlements[
            f"lifecycle:{digest(root['checkpoint'].plan.identity.model_dump(mode='json'))}"
        ] = now
    flow.stats_json = stats.model_copy(update={"settlements": settlements}).model_dump(mode="json")
