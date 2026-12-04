"""V2 run commands. Call under one SQLite IMMEDIATE transaction, then commit."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.job import FlowRun, TaskRun
from app.services.search_execution_models import (
    ExecutionConflict,
    Issue,
    JdCheckpoint,
    JdCounts,
    ListCheckpoint,
    Metrics,
    PauseRequest,
    Progress,
    ResumeRequest,
    RunStats,
    Safety,
    StartRequest,
)
from app.services.search_models import Selection, digest
from app.services.search_planner import build_task, compile_selection
from app.sources.config import site_config

OPEN = {"pending", "running", "waiting", "paused", "blocked"}
TASK_TERMINAL = {"completed", "expanded", "truncated", "failed", "superseded"}
JD_KEY = '{"v":2,"kind":"jd"}'


def is_v2(flow: FlowRun | None) -> bool:
    return bool(flow and (flow.stats_json or {}).get("schemaVersion") == 2)


def tasks_for(session: Session, flow: FlowRun) -> list[TaskRun]:
    return list(
        session.scalars(select(TaskRun).where(TaskRun.flow_run_id == flow.id).order_by(TaskRun.id))
    )


def current_run(session: Session, source: str, *, open_only: bool = False) -> FlowRun | None:
    statement = select(FlowRun).where(FlowRun.site == source)
    if open_only:
        return session.scalar(statement.where(FlowRun.status.in_(OPEN)))
    statement = statement.where(FlowRun.stats_json["schemaVersion"].as_integer() == 2)
    # One round trip even when no run is open; the indexed open-site lookup and
    # latest-ID lookup avoid sorting/materializing every historical plan JSON.
    active_id = (
        statement.with_only_columns(FlowRun.id)
        .where(FlowRun.status.in_(OPEN))
        .limit(1)
        .correlate(None)
        .scalar_subquery()
    )
    latest_id = (
        statement.with_only_columns(FlowRun.id)
        .order_by(FlowRun.id.desc())
        .limit(1)
        .correlate(None)
        .scalar_subquery()
    )
    return session.scalar(select(FlowRun).where(FlowRun.id == func.coalesce(active_id, latest_id)))


def require_run(session: Session, run_id: int) -> FlowRun:
    flow = session.get(FlowRun, run_id)
    if not is_v2(flow):
        raise ExecutionConflict("V2 run unavailable; legacy history is read-only")
    RunStats.model_validate(flow.stats_json)
    return flow


def execution_task(
    session: Session,
    flow: FlowRun,
    task_id: int,
    epoch: int,
    owner: str,
    attempt: int,
) -> TaskRun:
    if (
        flow.status not in {"running", "waiting"}
        or flow.execution_epoch != epoch
        or flow.executor_owner_id != owner
        or flow.current_task_run_id != task_id
    ):
        raise ExecutionConflict("stale execution binding")
    task = session.get(TaskRun, task_id)
    if task is None or task.flow_run_id != flow.id or task.site != flow.site:
        raise ExecutionConflict("task does not belong to run")
    if task.status not in {"running", "waiting"}:
        raise ExecutionConflict("task is not executable")
    checkpoint = task.checkpoint_json
    expected = (
        ListCheckpoint.model_validate(checkpoint).progress.attempt
        if task.kind == "list"
        else JdCheckpoint.model_validate(checkpoint).activation_count
    )
    if expected != attempt:
        raise ExecutionConflict("stale task attempt")
    return task


def check_admission(session: Session, source: str) -> None:
    from app.services.risk import risk_state

    if not site_config(source).automation_enabled:
        raise ExecutionConflict("automation disabled")
    state = risk_state(session, source)
    if state.confirmation_required or state.listing_locked_until or state.locked_until:
        raise ExecutionConflict("risk brake requires resolution")
    if state.listing_budget.exhausted:
        raise ExecutionConflict("listing_daily_cap")


def _safety(session: Session, source: str, now: datetime) -> Safety:
    config = site_config(source)
    previous = session.scalar(
        select(FlowRun).where(FlowRun.site == source).order_by(FlowRun.id.desc())
    )
    raw = previous.stats_json if previous else {}
    raw = raw.get("metrics", {}).get("safety", {}) if is_v2(previous) else raw
    memory_floor = 0
    memory_until = None
    for historical in session.scalars(select(FlowRun).where(FlowRun.site == source)):
        history = historical.stats_json or {}
        history = history.get("metrics", {}).get("safety", {}) if is_v2(historical) else history
        until = history.get("listingRiskMemoryUntil")
        if until and datetime.fromisoformat(until).astimezone(UTC) > now:
            memory_floor = max(memory_floor, int(history.get("listingRiskFloorSeconds", 0)))
            memory_until = max(
                filter(None, (memory_until, until)), key=lambda value: datetime.fromisoformat(value)
            )
    return Safety(
        listing_interval_seconds=max(
            config.listing_interval_min_seconds
            if int(raw.get("listingIntervalSeconds", 0)) > 0
            else config.listing_interval_start_seconds,
            config.action_min_interval_seconds,
            int(raw.get("listingIntervalSeconds", 0)),
            memory_floor,
        ),
        listing_clean_pages=int(raw.get("listingCleanPages", 0)),
        listing_rate_changed_at=raw.get("listingRateChangedAt") or now,
        listing_risk_floor_seconds=memory_floor,
        listing_risk_memory_until=memory_until,
    )


def activate(session: Session, flow: FlowRun, now: datetime) -> None:
    tasks = tasks_for(session, flow)
    pending = [task for task in tasks if task.status not in TASK_TERMINAL]
    pending.sort(
        key=lambda task: (
            task.kind == "jd",
            tuple(task.checkpoint_json.get("plan", {}).get("orderPath", ())),
            task.id,
        )
    )
    if not pending:
        flow.status = "completed"
        flow.execution_epoch += 1
        flow.executor_owner_id = None
        flow.current_task_run_id = None
        flow.ended_at = now
        session.flush()
        from app.services.search_lifecycle import settle

        settle(session, flow)
        return
    task = pending[0]
    if task.kind == "list":
        cp = ListCheckpoint.model_validate(task.checkpoint_json)
        task.checkpoint_json = ListCheckpoint(
            **{
                **cp.model_dump(by_alias=False),
                "progress": Progress(attempt=cp.progress.attempt + 1),
                "coverage": "unproven",
                "issues": tuple(issue for issue in cp.issues if issue.code != "interrupted"),
                "activation_count": 0,
                "activation_progress": (task.pages, task.jobs, task.jd_count),
            },
        ).model_dump(mode="json")
        task.status = "running"
        flow.status = "running"
    else:
        cp = JdCheckpoint.model_validate(task.checkpoint_json)
        task.checkpoint_json = JdCheckpoint(
            **{**cp.model_dump(by_alias=False), "activation_count": cp.activation_count + 1},
        ).model_dump(mode="json")
        from app.services.search_jd import prepare_history

        prepare_history(session, flow, now)
        task.status = "waiting"
        flow.status = "waiting"
    task.started_at = task.started_at or now
    task.ended_at = None
    task.stop_reason = None
    task.updated_at = now
    flow.current_task_run_id = task.id
    from app.services.search_events import enforce_invariants

    enforce_invariants(session, flow)


def pause_run(session: Session, flow: FlowRun, reason: str, now: datetime) -> None:
    if flow.status not in OPEN:
        raise ExecutionConflict("terminal run cannot pause")
    task = session.get(TaskRun, flow.current_task_run_id)
    if task is None or task.status in TASK_TERMINAL:
        raise ExecutionConflict("run has no current nonterminal task")
    flow.status = task.status = "paused"
    flow.stop_reason = task.stop_reason = reason
    flow.execution_epoch += 1
    flow.executor_owner_id = None
    flow.ended_at = task.ended_at = None
    flow.updated_at = task.updated_at = now
    if task.kind == "list":
        cp = ListCheckpoint.model_validate(task.checkpoint_json)
        task.checkpoint_json = cp.model_copy(
            update={
                "coverage": "partial",
                "issues": (*cp.issues, Issue(task_id=task.id, code="interrupted")),
            }
        ).model_dump(mode="json")
    from app.services.search_execution_facts import refresh_facts

    refresh_facts(session, flow)


def start(session: Session, request: StartRequest) -> FlowRun:
    from app.services.execution_claims import admit_flow

    intent = admit_flow(session, request.source, request)
    # Canonical selection order does not affect UUID replay identity.
    selection = Selection(
        source=request.source,
        cities=tuple(sorted(request.cities)),
        directions=tuple(sorted(request.directions)),
        preset=request.preset,
    )
    request_hash = digest(
        {
            **request.model_dump(mode="json"),
            **selection.model_dump(mode="json"),
        }
    )
    previous_request = session.scalar(
        select(FlowRun).where(FlowRun.start_request_id == str(request.request_id))
    )
    if previous_request is not None:
        if previous_request.start_request_hash != request_hash:
            raise ExecutionConflict("requestId reused with different content")
        return previous_request
    plan = compile_selection(selection)
    if plan.plan_digest != request.plan_digest:
        raise ExecutionConflict("plan changed; refresh preview")
    old = current_run(session, request.source, open_only=True)
    if (old.id if old else None) != request.expected_current_run_id:
        raise ExecutionConflict("current run changed; refresh status")
    check_admission(session, request.source)
    now = datetime.now(UTC)
    safety = _safety(session, request.source, now)
    # Both superseded/new facts project the same observation universe. Keep this
    # snapshot local to this command; no cross-transaction cache or second truth.
    from app.services.search_jd import candidate_scope, observed_scope

    previous_policy = (
        RunStats.model_validate(old.stats_json).snapshot.jd_policy if old and is_v2(old) else "none"
    )
    need_recent = site_config(request.source).active_window_days <= 0 or "recent_only" in {
        plan.jd_policy,
        previous_policy,
    }
    observed = (
        observed_scope(
            session,
            request.source,
            candidate_jobs=candidate_scope(session, request.source),
            ids_only=True,
            need_recent=need_recent,
        )
        if plan.jd_policy != "none"
        or (
            old
            and is_v2(old)
            and RunStats.model_validate(old.stats_json).snapshot.jd_policy != "none"
        )
        else None
    )
    shared_pending = None
    if (
        old
        and is_v2(old)
        and RunStats.model_validate(old.stats_json).snapshot.jd_policy == plan.jd_policy
    ):
        from app.services.search_jd import pending_ids

        shared_pending = pending_ids(session, old, observed=observed)
    if old:
        old.status = "superseded"
        old.execution_epoch += 1
        old.executor_owner_id = None
        old.current_task_run_id = None
        old.ended_at = old.updated_at = now
        old.stop_reason = "new_start"
        for task in tasks_for(session, old):
            if task.status not in TASK_TERMINAL | {"skipped", "stopped", "needs_split"}:
                task.status = "superseded"
                task.stop_reason = "new_start"
                task.ended_at = task.updated_at = now
        session.flush()  # Release the unique open-site slot inside this transaction.
        if is_v2(old):
            from app.services.search_execution_facts import refresh_facts

            refresh_facts(session, old, observed_scope=observed, pending=shared_pending)
    stats = RunStats(
        snapshot=plan,
        metrics=Metrics(
            regular_satisfied=False if plan.scope == "regular" else None,
            jd=JdCounts(as_of=now),
            safety=safety,
        ),
    )
    flow = FlowRun(
        flow="search_collection",
        site=request.source,
        trigger="manual",
        mode=plan.preset,
        local_date=now.astimezone(ZoneInfo(site_config(request.source).timezone))
        .date()
        .isoformat(),
        status="pending",
        execution_epoch=1,
        executor_owner_id=str(request.executor_owner_id),
        start_request_id=str(request.request_id),
        start_request_hash=request_hash,
        stats_json=stats.model_dump(mode="json"),
        started_at=now,
        created_at=now,
        updated_at=now,
    )
    session.add(flow)
    session.flush()
    for root in plan.roots:
        session.add(
            TaskRun(
                flow_run_id=flow.id,
                site=flow.site,
                kind="list",
                term=root.identity.query,
                filters_json=root.identity.model_dump(mode="json")["filters"],
                filters_key=root.identity.key,
                status="pending",
                checkpoint_json=ListCheckpoint(plan=root).model_dump(mode="json"),
            )
        )
    if plan.jd_policy != "none":
        session.add(
            TaskRun(
                flow_run_id=flow.id,
                site=flow.site,
                kind="jd",
                term="",
                filters_json={},
                filters_key=JD_KEY,
                status="pending",
                checkpoint_json=JdCheckpoint(policy=plan.jd_policy).model_dump(mode="json"),
            )
        )
    session.flush()
    activate(session, flow, now)
    from app.services.search_execution_facts import refresh_facts

    refresh_facts(session, flow, observed_scope=observed, pending=shared_pending)
    if intent:
        intent.status = "confirmed"
        intent.confirmed_flow_run_id = flow.id
        intent.released_at = intent.updated_at = now
        session.flush()
    return flow


def claim_notification(session: Session, run_id: int) -> bool:
    flow = require_run(session, run_id)
    stats = RunStats.model_validate(flow.stats_json)
    key = "notification:terminal" if flow.status not in OPEN else "notification:list"
    if flow.status in OPEN and stats.metrics.list_state != "ended":
        return False
    if key in stats.settlements:
        return False
    flow.stats_json = RunStats(
        **{
            **stats.model_dump(by_alias=False),
            "settlements": {**stats.settlements, key: datetime.now(UTC)},
        }
    ).model_dump(mode="json")
    return True


def pause(session: Session, run_id: int, request: PauseRequest) -> FlowRun:
    flow = require_run(session, run_id)
    if (
        flow.status == "paused"
        and flow.execution_epoch == request.expected_epoch + 1
        and flow.stop_reason == request.reason
    ):
        return flow
    if flow.execution_epoch != request.expected_epoch:
        raise ExecutionConflict("stale pause epoch")
    pause_run(session, flow, request.reason, datetime.now(UTC))
    return flow


def resume(session: Session, run_id: int, request: ResumeRequest) -> FlowRun:
    flow = require_run(session, run_id)
    from app.services.execution_claims import admit_flow

    admit_flow(session, flow.site)
    if (
        flow.status in {"running", "waiting"}
        and flow.execution_epoch == request.expected_epoch + 1
        and flow.executor_owner_id == str(request.executor_owner_id)
    ):
        return flow
    if (
        flow.status != "paused"
        or flow.execution_epoch != request.expected_epoch
        or current_run(session, flow.site, open_only=True).id != flow.id
    ):
        raise ExecutionConflict("run cannot resume at this epoch")
    if flow.stop_reason == "filter_invariant":
        raise ExecutionConflict("filter invariant requires explicit repair confirmation")
    check_admission(session, flow.site)
    stats = RunStats.model_validate(flow.stats_json)
    # Validate frozen identities against currently enabled capabilities without
    # recompiling the profile or changing any requested depth or direction.
    for task in tasks_for(session, flow):
        if task.kind != "list":
            continue
        root = ListCheckpoint.model_validate(task.checkpoint_json).plan
        if root.identity.city_key not in stats.snapshot.cities:
            raise ExecutionConflict("task outside frozen city selection")
        current = build_task(
            source=flow.site,
            city_key=root.identity.city_key,
            query=root.identity.query,
            requirements=root.direction_requirements,
            order_path=root.order_path,
            filters=dict(root.identity.filters),
            split_path=root.split_path,
        )
        if current.identity != root.identity or current.segment_limit != root.segment_limit:
            raise ExecutionConflict("frozen execution capability changed")
    flow.execution_epoch += 1
    flow.executor_owner_id = str(request.executor_owner_id)
    flow.stop_reason = None
    flow.updated_at = datetime.now(UTC)
    activate(session, flow, flow.updated_at)
    from app.services.search_execution_facts import refresh_facts

    refresh_facts(session, flow)
    return flow
