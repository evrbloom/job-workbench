"""V2 JD consumer: frozen observed scopes, existing queue policy and permits."""

import json
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from sqlalchemy import Integer, String, case, func, literal, or_, select
from sqlalchemy.orm import Session

from app.models.job import (
    FlowRun,
    InteractionEvent,
    Job,
    JobSnapshot,
    SearchObservation,
    SearchRun,
    TaskRun,
)
from app.services.query_relations import ids, json_relation
from app.services.search_execution_models import ExecutionConflict, JdCheckpoint, RunStats
from app.sources.config import site_config


def recent_start(source: str) -> datetime:
    timezone = ZoneInfo(site_config(source).timezone)
    today = datetime.now(UTC).astimezone(timezone).date()
    return datetime.combine(today - timedelta(days=2), datetime.min.time(), timezone).astimezone(
        UTC
    )


def candidate_scope(session, source):
    """Necessary automatic JD reasons, before grouping repeated observations.

    The exact queue still decides membership; loaded rows bypass the SQL reason
    filter so unflushed description/fetch overrides retain ORM semantics.
    """
    loaded = [key[1][0] for key, job in session.identity_map.items() if isinstance(job, Job)]
    changed = select(JobSnapshot.id).where(
        JobSnapshot.job_id == Job.id,
        JobSnapshot.captured_at > Job.detail_fetched_at,
        JobSnapshot.captured_at >= recent_start(source),
    )
    config = site_config(source)
    # The source index supplies IDs; primary-key lookups then avoid reading
    # wide Job rows in fingerprint order on a cold database copy.
    statement = select(Job.id).where(
        Job.id.in_(select(Job.id).where(Job.source == source).correlate(None)),
        Job.source_job_id.is_not(None),
        Job.lifecycle_status.not_in(("paused", "closed")),
    )
    if config.detail_queue_skip_excluded:
        statement = statement.where(or_(Job.match_band.is_(None), Job.match_band != "excluded"))
    if config.detail_queue_job_types:
        statement = statement.where(Job.job_type.in_(config.detail_queue_job_types))
    if config.active_window_days > 0:
        statement = statement.where(
            Job.last_seen_at >= datetime.now(UTC) - timedelta(days=config.active_window_days)
        )
    return statement.where(
        or_(
            func.job_hunter_has_usable_detail(Job.description) == 0,
            changed.exists(),
            Job.id.in_(ids(loaded)),
        )
    )


def observed_scope(
    session: Session, source: str, *, candidate_jobs=None, ids_only=False, need_recent=True
):
    """Retain each observation's frozen priority/city, including paused/replaced runs."""
    config = site_config(source)
    cutoff = recent_start(source)
    recent_or_backlog = SearchObservation.seen_at >= cutoff
    if config.active_window_days > 0:
        recent_or_backlog = or_(
            recent_or_backlog,
            SearchObservation.job_id.in_(
                select(Job.id).where(
                    Job.source == source,
                    Job.last_seen_at
                    >= datetime.now(UTC) - timedelta(days=config.active_window_days),
                )
            ),
        )
    if candidate_jobs is not None:
        recent_or_backlog = recent_or_backlog & SearchObservation.job_id.in_(candidate_jobs)
    # Qualify the small run/task relation once. Never hydrate per-observation
    # checkpoint/stats JSON (one task can have thousands of observations).
    snapshots = dict(
        session.execute(
            select(TaskRun.id, TaskRun.checkpoint_json)
            .join(FlowRun, FlowRun.id == TaskRun.flow_run_id)
            .where(
                FlowRun.site == source,
                TaskRun.kind == "list",
                TaskRun.id.in_(select(SearchRun.task_run_id).where(SearchRun.source == source)),
            )
        ).all()
    )
    rows = session.execute(
        select(SearchRun.id, SearchRun.term, SearchRun.city_code, TaskRun.id, FlowRun.flow)
        .join(TaskRun, TaskRun.id == SearchRun.task_run_id)
        .join(FlowRun, FlowRun.id == TaskRun.flow_run_id)
        .where(SearchRun.source == source, FlowRun.site == source, TaskRun.kind == "list")
        .order_by(FlowRun.id, TaskRun.term, TaskRun.filters_key, SearchRun.id)
    )
    matched = defaultdict(set)
    recent = set()
    entries = {}
    priorities = set(site_config(source).detail_queue_priorities)
    from app.services.scope import scope_service
    from app.services.search_execution_models import ListCheckpoint

    checkpoints = {}
    qualifying = {}
    for run_id, term, city, task_id, flow_name in rows:
        cp = snapshots[task_id] or {}
        if cp.get("schemaVersion") == 2:
            if task_id not in checkpoints:
                checkpoints[task_id] = ListCheckpoint.model_validate(cp).plan
            plan = checkpoints[task_id]
            if city != plan.identity.city_code or term != plan.identity.query:
                continue
            requirements = [r for r in plan.direction_requirements if r.priority in priorities]
            if not requirements:
                continue
            priority = min(
                (r.priority for r in requirements),
                key=lambda v: {"p0": 0, "p1": 1, "p2": 2, "spare": 3}[v],
            )
        elif (flow_name == "today_collection" or flow_name.startswith("weekly_census:")) and cp.get(
            "track", "main"
        ) == "main":
            # Legacy observations are outside scope when Xi'an is not enabled.
            if "xian" not in scope_service.scope(source).cities:
                continue
            xian = scope_service.city_code(source, "xian")
            if city != xian:
                continue
            priority = cp.get("priority", "unknown")
            if priority not in priorities:
                continue
        else:
            continue
        if not term:
            continue
        qualifying[run_id] = (term, priority)
    if not qualifying:
        return matched, recent, []
    now = datetime.now(UTC)
    # A future-dated observation must not hide an earlier in-window observation.
    seen_recent = func.max(
        case(
            ((SearchObservation.seen_at >= cutoff) & (SearchObservation.seen_at <= now), 1), else_=0
        )
    )
    priority_order = ("p0", "p1", "p2", "spare")
    qualified = json_relation(
        [
            (run_id, term, priority_order.index(priority), ordinal)
            for ordinal, (run_id, (term, priority)) in enumerate(qualifying.items())
        ],
        [("run_id", Integer), ("term", String), ("priority", Integer), ("ordinal", Integer)],
        "qualified_runs",
    )
    if ids_only and candidate_jobs is not None:
        # Stop at the first qualifying observation for each necessary candidate;
        # no historical term sorting/grouping is consumed by the ID projection.
        candidates = (
            candidate_jobs.correlate(None).cte("jd_candidate_jobs").prefix_with("MATERIALIZED")
        )
        evidence = (
            select(SearchObservation.id)
            .where(
                SearchObservation.job_id == Job.id,
                SearchObservation.run_id.in_(select(qualified.c.run_id)),
            )
            .correlate(Job)
        )
        comparable = SearchObservation.seen_at >= cutoff
        if config.active_window_days > 0:
            comparable = or_(
                comparable,
                Job.last_seen_at >= datetime.now(UTC) - timedelta(days=config.active_window_days),
            )
        # Backlog ID membership only needs any qualifying observation. Its
        # display daily/backlog counters are not consumed by pending_ids.
        # Recent-only policies still require the independent in-window proof.
        recent_evidence = (
            evidence.where(
                SearchObservation.seen_at >= cutoff, SearchObservation.seen_at <= now
            ).exists()
            if need_recent
            else literal(False)
        )
        for job_id, is_recent in session.execute(
            select(Job.id, recent_evidence)
            .select_from(candidates)
            .join(Job, Job.id == candidates.c.id)
            .where(evidence.where(comparable).exists())
        ):
            matched[job_id]  # Membership-only caller never reads term/tier values.
            if is_recent:
                recent.add(job_id)
        return matched, recent, []
    pairs = (
        select(
            SearchObservation.job_id.label("job_id"),
            qualified.c.term,
            qualified.c.priority,
            func.min(qualified.c.ordinal).label("ordinal"),
            seen_recent.label("recent"),
        )
        .select_from(qualified)
        .join(SearchObservation, SearchObservation.run_id == qualified.c.run_id)
        .where(recent_or_backlog)
        .group_by(qualified.c.term, SearchObservation.job_id, qualified.c.priority)
    ).cte("scope_pairs")
    # Transfer compact integer arrays per frozen term rather than repeating term
    # strings and datetime decoders for every historical observation identity.
    observations = []
    for term, rank, packed in session.execute(
        select(
            pairs.c.term,
            pairs.c.priority,
            func.json_group_array(func.json_array(pairs.c.job_id, pairs.c.recent, pairs.c.ordinal)),
        ).group_by(pairs.c.term, pairs.c.priority)
    ):
        observations.extend(
            (ordinal, job_id, term, rank, recent) for job_id, recent, ordinal in json.loads(packed)
        )
    observations.sort(key=lambda row: row[0])
    priority_rank = {"p0": 0, "p1": 1, "p2": 2, "spare": 3}
    term_states = set()
    for _ordinal, job_id, term, rank, is_recent in observations:
        priority = priority_order[rank]
        key = term.casefold()
        if (term, rank) not in term_states:
            previous = entries.get(key)
            if previous is None or priority_rank.get(priority, 9) < {
                "p0": 0,
                "p1": 1,
                "p2": 2,
                "spare": 3,
            }.get(previous.priority, 9):
                entries[key] = SimpleNamespace(
                    term=term,
                    identity_term=term,
                    priority=priority,
                    tier="core" if priority == "p0" else "main",
                )
            term_states.add((term, rank))
        matched[job_id].add(term)
        if is_recent:
            recent.add(job_id)
    return matched, recent, list(entries.values())


def queue(session: Session, flow: FlowRun):
    from app.services.job_service import jd_pending

    return jd_pending(session, flow.site, None, 2**31 - 1, flow_id=flow.id)


def pending_ids(session: Session, flow: FlowRun, *, observed=None) -> set[int]:
    if RunStats.model_validate(flow.stats_json).snapshot.jd_policy == "none":
        return set()
    from app.services.job_service import jd_pending

    if observed is None:
        observed = observed_scope(
            session,
            flow.site,
            candidate_jobs=candidate_scope(session, flow.site),
            ids_only=True,
            need_recent=(
                site_config(flow.site).active_window_days <= 0
                or RunStats.model_validate(flow.stats_json).snapshot.jd_policy == "recent_only"
            ),
        )
    return {
        item["id"]
        for item in jd_pending(
            session,
            flow.site,
            None,
            2**31 - 1,
            flow_id=flow.id,
            _candidate_ids_only=True,
            _observed_scope=observed,
        )[0]
    }


def prepare_history(session: Session, flow: FlowRun, now: datetime):
    """Only called when lists end; site-wide markers survive run/city changes."""
    stats = RunStats.model_validate(flow.stats_json)
    if stats.snapshot.scope != "regular":
        return
    settlements = dict(stats.settlements)
    histories = list(session.scalars(select(FlowRun).where(FlowRun.site == flow.site)))
    initialized = any(
        (f.stats_json or {}).get("historyJdExcludedAt")
        or (f.stats_json or {}).get("settlements", {}).get("historyJdInitialized")
        for f in histories
    )
    if not initialized:
        for job in session.scalars(
            select(Job).where(
                Job.source == flow.site,
                Job.detail_fetched_at.is_(None),
                Job.auto_jd_excluded_at.is_(None),
                Job.first_seen_at < flow.started_at,
            )
        ):
            job.auto_jd_excluded_at = now
        settlements["historyJdInitialized"] = now
    cutoff = recent_start(flow.site)
    key = f"jdExpiry:{cutoff.isoformat()}"
    if not any((f.stats_json or {}).get("settlements", {}).get(key) for f in histories):
        from app.services.title_relevance import title_relevance

        for job in session.scalars(
            select(Job).where(
                Job.source == flow.site,
                Job.detail_fetched_at.is_(None),
                Job.auto_jd_excluded_at.is_(None),
                Job.first_seen_at < cutoff,
            )
        ):
            if title_relevance(job.title, flow.site) != "title_none":
                job.auto_jd_excluded_at = now
        settlements[key] = now
    flow.stats_json = stats.model_copy(update={"settlements": settlements}).model_dump(mode="json")
    session.flush()


def update_jd(session, flow, task, event, receipt):
    from app.services.search_execution import activate

    cp = JdCheckpoint.model_validate(task.checkpoint_json)
    candidates = queue(session, flow)
    pending = candidates[3]
    now = datetime.now(UTC)
    if event.event == "natural_end" and pending:
        raise ExecutionConflict("eligible JD candidates remain")
    if event.event not in {"natural_end", "waiting", "progress"}:
        raise ExecutionConflict("JD completion requires an exhausted server queue")
    task.jd_count = (
        session.scalar(
            select(func.count(InteractionEvent.id)).where(
                InteractionEvent.source == flow.site,
                InteractionEvent.event_type == "viewed_detail",
                InteractionEvent.origin == "auto",
                InteractionEvent.detail_trigger == "auto",
                InteractionEvent.occurred_at >= task.started_at,
            )
        )
        or 0
    )
    task.checkpoint_json = cp.model_copy(
        update={
            "progress": cp.progress.model_copy(
                update={"pending": pending, "completed": task.jd_count}
            ),
        }
    ).model_dump(mode="json")
    task.updated_at = flow.updated_at = now
    if event.event == "natural_end":
        stats = RunStats.model_validate(flow.stats_json)
        flow.stats_json = stats.model_copy(
            update={
                "settlements": {**stats.settlements, receipt: now},
            }
        ).model_dump(mode="json")
        task.status, task.stop_reason, task.ended_at = "completed", "queue_exhausted", now
        session.flush()
        activate(session, flow, now)
    else:
        task.status = flow.status = "waiting" if event.event == "waiting" else "running"
