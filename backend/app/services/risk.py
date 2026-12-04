from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from threading import Lock
from typing import Any, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import String, and_, case, func, literal, or_, select, update
from sqlalchemy.orm import Session, aliased

from app.models.job import (
    AutomationSetting,
    FlowRun,
    InteractionEvent,
    ResultBatch,
    RiskEvent,
    RiskPermit,
    SearchRun,
    SiteExecutionClaim,
    TaskRun,
)
from app.services.adaptive_pacing import backoff_for_risk, ramp_toward_faster, risk_memory_boundary
from app.services.listing_budget import ListingBudget, project_listing_budget
from app.services.query_relations import json_relation
from app.sources.config import site_config
from app.sources.types import DEFAULT_SOURCE

PERMIT_TTL = timedelta(seconds=30)
DEDUP_WINDOW = timedelta(minutes=10)
L1_LOCK = timedelta(hours=24)
L2_L3_LOCK = timedelta(hours=72)
L2_PENALTY = timedelta(days=7)
# Adaptive hourly JD rate: the user's hourly maximum must stay within these bounds.
HOURLY_MAX_LIMITS = (10, 120)
# Adaptive sites have no daily cap; this sentinel keeps the daily check inert.
NO_DAILY_CAP = 100_000
_permit_lock = Lock()


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _timezone(source: str) -> ZoneInfo:
    return ZoneInfo(site_config(source).timezone)


def _local_bounds(source: str, day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min, _timezone(source)).astimezone(UTC)
    return start, start + timedelta(days=1)


@dataclass(frozen=True)
class RiskState:
    source: str
    level: int
    locked_until: datetime | None
    listing_locked_until: datetime | None
    listing_lock_reason: str | None
    confirmation_required: bool
    pending_event_id: int | None
    cap_multiplier: float
    daily_cap: int
    hourly_cap: int
    today_used: int
    hour_used: int
    today_reserved: int
    hour_reserved: int
    clean_streak: int
    listing_budget: ListingBudget
    detail_rate_policy: str = "none"
    min_interval_seconds: int = 0
    total_daily_cap: int = 0
    total_today_used: int = 0
    adaptive_rate: bool = False
    hourly_max: int | None = None
    rate_changed_at: datetime | None = None
    next_ramp_at: datetime | None = None
    ceiling_rate: int | None = None
    ceiling_until: datetime | None = None
    execution_claim: dict[str, Any] | None = None
    effective_request_load: dict[str, int] | None = None


@dataclass(frozen=True)
class RiskEventResult:
    event: RiskEvent
    created: bool


@dataclass(frozen=True)
class PermitDecision:
    allowed: bool
    reason: str | None
    permit_id: str | None
    retry_at: datetime | None
    state: RiskState


def _expire_permits(session: Session, source: str, now: datetime) -> None:
    permits = session.scalars(
        select(RiskPermit).where(
            RiskPermit.source == source,
            RiskPermit.status == "reserved",
            RiskPermit.expires_at <= now,
        )
    )
    for permit in permits:
        permit.status = "expired"


def _interaction_count(
    session: Session,
    source: str,
    start: datetime,
    end: datetime,
    *,
    origin: str | None = None,
    triggers: tuple[str, ...] | None = None,
) -> int:
    statement = select(func.count(InteractionEvent.id)).where(
        InteractionEvent.source == source,
        InteractionEvent.event_type == "viewed_detail",
        InteractionEvent.occurred_at >= start,
        InteractionEvent.occurred_at < end,
    )
    if origin is not None:
        statement = statement.where(InteractionEvent.origin == origin)
    if triggers is not None:
        trigger_condition = InteractionEvent.detail_trigger.in_(triggers)
        if "unknown" in triggers:
            trigger_condition = trigger_condition | InteractionEvent.detail_trigger.is_(None)
        statement = statement.where(trigger_condition)
    return int(session.scalar(statement) or 0)


def _detail_slot_count(session: Session, source: str, start: datetime, end: datetime) -> int:
    """Count details that consume the staged automation/manual allowance."""

    return _interaction_count(
        session,
        source,
        start,
        end,
        triggers=("auto", "manual", "unknown"),
    )


def _fixed_daily_stages(source: str) -> bool:
    return site_config(source).detail_rate_policy == "fixed_stages"


def _reservation_count(
    session: Session,
    source: str,
    start: datetime,
    end: datetime,
    now: datetime,
) -> int:
    return int(
        session.scalar(
            select(func.count(RiskPermit.id)).where(
                RiskPermit.source == source,
                RiskPermit.status == "reserved",
                RiskPermit.expires_at > now,
                RiskPermit.reserved_at >= start,
                RiskPermit.reserved_at < end,
            )
        )
        or 0
    )


def _attempt_count(session: Session, source: str, start: datetime, end: datetime) -> int:
    return int(
        session.scalar(
            select(func.count(RiskPermit.id)).where(
                RiskPermit.source == source,
                # A granted permit that never produced a capture (failed navigation,
                # blocked page) is still a request the platform may have seen.
                RiskPermit.status.in_(("attempted", "expired")),
                RiskPermit.reserved_at >= start,
                RiskPermit.reserved_at < end,
            )
        )
        or 0
    )


def _latest_detail_attempt(session: Session, source: str) -> datetime | None:
    reserved_at = session.scalar(
        select(func.max(RiskPermit.reserved_at)).where(
            RiskPermit.source == source,
            RiskPermit.status.in_(("reserved", "expired", "attempted", "consumed")),
        )
    )
    return _utc(reserved_at) if reserved_at is not None else None


def _event_lock_end(event: RiskEvent, *, short: bool = False) -> datetime | None:
    if short:
        if event.kind == "verification":
            return _utc(event.occurred_at) + timedelta(minutes=30)
        if event.kind == "rate_limit":
            return _utc(event.occurred_at) + timedelta(minutes=60)
        if event.kind == "forced_logout":
            timezone = _timezone(event.source)
            tomorrow = _utc(event.occurred_at).astimezone(timezone).date() + timedelta(days=1)
            return datetime.combine(tomorrow, time.min, timezone).astimezone(UTC)
        return None
    if event.level == 1:
        return _utc(event.occurred_at) + L1_LOCK
    if event.level in {2, 3}:
        return _utc(event.occurred_at) + L2_L3_LOCK
    return None


def _is_brake_event(event: RiskEvent) -> bool:
    """Return whether the event must immediately stop site automation."""
    if event.origin == "imported":
        return False
    config = site_config(event.source)
    detail = event.detail_json or {}
    raw_code = detail.get("code")
    try:
        code = int(raw_code) if raw_code is not None else None
    except (TypeError, ValueError):
        code = None
    return code in config.brake_codes or (
        event.kind == "verification" and config.brake_on_verification
    )


def block_flow_for_risk_brake(
    session: Session,
    *,
    source: str,
    event: RiskEvent,
) -> FlowRun | None:
    """Block the active Flow immediately when a configured brake signal fires."""

    if not _is_brake_event(event):
        return None
    from app.services.execution_claims import open_claim, revoke

    claim = open_claim(session, source)
    if claim is not None and claim.kind == "standalone_jd":
        revoke(session, claim, "risk_confirmation")
    flow = session.scalar(
        select(FlowRun)
        .where(
            FlowRun.site == source,
            FlowRun.status.in_(("pending", "running", "waiting", "paused", "blocked")),
        )
        .order_by(FlowRun.id.desc())
        .limit(1)
    )
    if flow is None:
        return None
    if (flow.stats_json or {}).get("schemaVersion") != 2:
        return None
    from app.services.search_execution import pause_run

    if flow.status != "paused" or flow.stop_reason != "risk_confirmation":
        pause_run(session, flow, "risk_confirmation", _utc(event.occurred_at))
    session.flush()
    return flow


def automation_setting(session: Session, source: str) -> AutomationSetting:
    setting = session.get(AutomationSetting, source)
    if setting is None:
        setting = AutomationSetting(
            source=source,
            sprint_enabled=False,
            # Legacy non-null columns are retained in the database until a future
            # rebuild, but sprint mode itself was removed by D-042/T-027.
            sprint_daily_cap=30,
        )
        session.add(setting)
        session.flush()
    return setting


def _detail_flow_ready(
    session: Session,
    source: str,
    current: datetime,
    *,
    flow_run_id: int | None = None,
    task_run_id: int | None = None,
) -> tuple[bool, str | None]:
    active = session.scalar(
        select(FlowRun)
        .where(
            FlowRun.site == source,
            FlowRun.status.in_(("pending", "running", "waiting", "paused", "blocked")),
        )
        .order_by(FlowRun.id.desc())
    )
    if active is not None:
        from app.services.search_execution import is_v2

        if is_v2(active):
            from app.services.search_execution_models import RunStats

            task = session.get(TaskRun, active.current_task_run_id)
            ready = (
                active.status in {"running", "waiting"}
                and active.id == flow_run_id
                and task is not None
                and task.id == task_run_id
                and task.kind == "jd"
                and task.status in {"running", "waiting"}
                and RunStats.model_validate(active.stats_json).metrics.list_state == "ended"
            )
            return (True, None) if ready else (False, "flow_active")
        return False, "legacy_read_only"
    return False, "list_not_completed"


def _apply_detail_ramp(
    session: Session,
    source: str,
    setting: AutomationSetting,
    current: datetime,
    *,
    persist: bool = True,
) -> None:
    config = site_config(source)
    stages = config.detail_daily_stages
    if not _fixed_daily_stages(source) or not stages:
        return
    invalid_stage = setting.detail_daily_stage not in stages
    stage = setting.detail_daily_stage if not invalid_stage else stages[0]
    setting.detail_daily_stage = stage
    today = current.astimezone(_timezone(source)).date()
    today_start, _ = _local_bounds(source, today)
    start, end = _local_bounds(source, today - timedelta(days=1))
    today_risk = (
        select(RiskEvent.id).where(
            RiskEvent.source == source,
            RiskEvent.level > 0,
            RiskEvent.classification.in_(("pending", "confirmed_risk")),
            RiskEvent.occurred_at >= today_start,
            RiskEvent.occurred_at <= current,
        )
    ).scalar_subquery()
    previous_risk = (
        select(func.count(RiskEvent.id))
        .where(
            RiskEvent.source == source,
            RiskEvent.level > 0,
            RiskEvent.classification.in_(("pending", "confirmed_risk")),
            RiskEvent.occurred_at >= start,
            RiskEvent.occurred_at < end,
        )
        .scalar_subquery()
    )
    previous_used = (
        select(func.count(InteractionEvent.id))
        .where(
            InteractionEvent.source == source,
            InteractionEvent.event_type == "viewed_detail",
            InteractionEvent.origin == "auto",
            InteractionEvent.occurred_at >= start,
            InteractionEvent.occurred_at < end,
        )
        .scalar_subquery()
    )
    risk_today, risk_count, used = session.execute(
        select(today_risk, previous_risk, previous_used)
    ).one()
    if risk_today is not None:
        if persist and stage != stages[0]:
            # Remember the stage this event took away, so a "benign" classification
            # (e.g. an expired login session) can give it back instead of forcing a
            # multi-day climb through the ladder again.
            event = session.get(RiskEvent, risk_today)
            if event is not None and "stageBeforeReset" not in (event.context_json or {}):
                event.context_json = {**(event.context_json or {}), "stageBeforeReset": stage}
        setting.detail_daily_stage = stages[0]
        setting.detail_stage_date = today.isoformat()
        setting.updated_at = current
        if persist:
            session.flush()
        return
    if invalid_stage:
        setting.detail_stage_date = today.isoformat()
        setting.updated_at = current
        if persist:
            session.flush()
        return
    if setting.detail_stage_date == today.isoformat():
        return
    if risk_count == 0 and used * 2 >= stage:
        index = stages.index(stage)
        setting.detail_daily_stage = stages[min(index + 1, len(stages) - 1)]
    setting.detail_stage_date = today.isoformat()
    setting.updated_at = current
    if persist:
        session.flush()


@dataclass(frozen=True)
class AdaptiveRate:
    rate: int
    maximum: int
    changed_at: datetime
    next_ramp_at: datetime | None
    ceiling_rate: int | None
    ceiling_until: datetime | None


def _adaptive_rate(
    session: Session,
    source: str,
    setting: AutomationSetting,
    lock_events: list[RiskEvent],
    now: datetime,
    *,
    persist: bool = True,
) -> AdaptiveRate:
    """Current hourly JD rate for an adaptive site (resolved JD template, 2026-10-20).

    - A risk event after the last change backs the rate off: verification halves it
      (never below the floor), a rate limit or logout/ban resets it to the floor.
    - Otherwise, after `jd_rate_clean_hours` clean hours in which at least half of the
      capacity was actually used, the rate rises by `jd_rate_step`.
    - The rate never exceeds the user's hourly maximum.
    """

    config = site_config(source)
    user_maximum = setting.hourly_max or config.jd_rate_default_max
    floor = min(config.jd_rate_floor, user_maximum)
    rate = setting.hourly_current or min(config.jd_rate_start, user_maximum)
    changed_at = _utc(setting.rate_changed_at) if setting.rate_changed_at else now
    changed = setting.rate_changed_at is None or setting.hourly_current is None

    def effective_at(event: RiskEvent) -> datetime:
        occurred_at = _utc(event.occurred_at)
        if event.classified_at is None:
            return occurred_at
        return max(occurred_at, _utc(event.classified_at))

    later = sorted(
        (event for event in lock_events if effective_at(event) > changed_at),
        key=effective_at,
    )
    window = timedelta(hours=config.jd_rate_clean_hours)
    for event in later:
        setting.ceiling_rate = risk_memory_boundary(
            rate,
            step=config.jd_rate_step,
            safer_limit=floor,
            faster_when_higher=True,
        )
        setting.ceiling_until = _utc(event.occurred_at) + timedelta(hours=72)
        rate = backoff_for_risk(
            rate,
            safer_limit=floor,
            kind="verification" if event.kind == "verification" and event.level < 3 else "hard",
            faster_when_higher=True,
        )
        # A pending event is intentionally invisible to adaptive memory.  When
        # the user later confirms it, process it once at classification time,
        # while the lock and 72-hour memory window still originate at the event.
        changed_at = effective_at(event)
        changed = True
    ceiling_until = _utc(setting.ceiling_until) if setting.ceiling_until else None
    ceiling_rate = setting.ceiling_rate if ceiling_until and ceiling_until > now else None
    maximum = min(user_maximum, ceiling_rate) if ceiling_rate is not None else user_maximum
    used = _interaction_count(session, source, now - window, now + timedelta(microseconds=1))
    if not later and rate < maximum and now - changed_at >= window:
        if used * 2 >= rate * config.jd_rate_clean_hours:
            rate = ramp_toward_faster(
                rate,
                fastest=maximum,
                step=config.jd_rate_step,
                faster_when_higher=True,
            )
        # Start a fresh clean-activity window even when the preceding interval
        # was idle or too quiet. This prevents an old timestamp from making the
        # first hour after a long idle period look eligible for an immediate ramp.
        changed_at = now
        changed = True
    if rate > maximum:
        rate = maximum
        changed = True
    if changed:
        setting.hourly_current = rate
        setting.rate_changed_at = changed_at
        if persist:
            session.flush()
    candidate = changed_at + window
    next_ramp_at = candidate if rate < maximum and used > 0 and candidate > now else None
    return AdaptiveRate(
        rate, user_maximum, changed_at, next_ramp_at, setting.ceiling_rate, ceiling_until
    )


def update_hourly_max(session: Session, *, source: str, hourly_max: int) -> AutomationSetting:
    """Set the user's hourly maximum for an adaptive site; the current rate follows it down."""

    if site_config(source).detail_rate_policy != "adaptive":
        raise ValueError(f"adaptive hourly rate is not enabled for {source}")
    low, high = HOURLY_MAX_LIMITS
    if not low <= hourly_max <= high:
        raise ValueError(f"hourly maximum must be between {low} and {high}")
    setting = automation_setting(session, source)
    setting.hourly_max = hourly_max
    if setting.hourly_current is not None and setting.hourly_current > hourly_max:
        setting.hourly_current = hourly_max
        setting.rate_changed_at = datetime.now(UTC)
    setting.updated_at = datetime.now(UTC)
    session.commit()
    return setting


def _clean_streak(
    session: Session,
    source: str,
    now: datetime,
    reset_at: datetime | None,
    confirmed_events: list[RiskEvent],
) -> int:
    timezone = _timezone(source)
    today = now.astimezone(timezone).date()
    if reset_at is not None:
        local_reset = _utc(reset_at).astimezone(timezone)
        earliest = local_reset.date()
        if local_reset.timetz().replace(tzinfo=None) != time.min:
            earliest += timedelta(days=1)
    else:
        earliest = today - timedelta(days=30)
    yesterday = today - timedelta(days=1)
    # Reuse loaded evidence; idle days neither earn a day nor break the streak.
    risk_days = [
        _utc(event.occurred_at).astimezone(timezone).date()
        for event in confirmed_events
        if event.level > 0
    ]
    last_risk = max((day for day in risk_days if earliest <= day <= yesterday), default=None)
    if last_risk is not None:
        earliest = last_risk + timedelta(days=1)
    boundaries = []
    while earliest <= yesterday:
        start, end = _local_bounds(source, earliest)
        boundaries.append(
            [
                start.replace(tzinfo=None).isoformat(" ", timespec="microseconds"),
                end.replace(tzinfo=None).isoformat(" ", timespec="microseconds"),
            ]
        )
        earliest += timedelta(days=1)
    if not boundaries:
        return 0
    days = json_relation(boundaries, [("start", String), ("end", String)], "clean_days")
    active = (
        select(InteractionEvent.id)
        .where(
            InteractionEvent.source == source,
            InteractionEvent.event_type == "viewed_detail",
            InteractionEvent.origin == "auto",
            InteractionEvent.occurred_at >= days.c.start,
            InteractionEvent.occurred_at < days.c.end,
        )
        .correlate(days)
        .exists()
    )
    return int(session.scalar(select(func.count()).select_from(days).where(active)) or 0)


def risk_state(
    session: Session, source: str = DEFAULT_SOURCE, now: datetime | None = None
) -> RiskState:
    return _risk_state(session, source, now, persist=True)


def project_risk_state(
    session: Session,
    source: str = DEFAULT_SOURCE,
    now: datetime | None = None,
) -> RiskState:
    """Compute the same effective policy without touching ORM state or issuing writes."""
    with session.no_autoflush:
        return _risk_state(session, source, now, persist=False)


def _risk_state(
    session: Session,
    source: str,
    now: datetime | None,
    *,
    persist: bool,
) -> RiskState:
    current = _utc(now or datetime.now(UTC))
    claim_json = (
        select(
            func.json_object(
                "site",
                SiteExecutionClaim.site,
                "sessionId",
                SiteExecutionClaim.claim_id,
                "kind",
                SiteExecutionClaim.kind,
                "executorOwnerId",
                SiteExecutionClaim.executor_owner_id,
                "executionEpoch",
                SiteExecutionClaim.execution_epoch,
                "candidatePolicy",
                SiteExecutionClaim.candidate_policy,
                "status",
                SiteExecutionClaim.status,
                "stopReason",
                SiteExecutionClaim.stop_reason,
                "flowRequestId",
                SiteExecutionClaim.flow_request_id,
            )
        )
        .where(SiteExecutionClaim.site == source)
        .order_by(SiteExecutionClaim.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    anchor = select(literal(source).label("source")).subquery()
    stored, raw_claim = session.execute(
        select(AutomationSetting, claim_json)
        .select_from(anchor)
        .outerjoin(AutomationSetting, AutomationSetting.source == anchor.c.source)
    ).one()
    execution_claim = json.loads(raw_claim) if raw_claim else None
    if persist:
        setting = stored or automation_setting(session, source)
    else:
        # Rate calculations may update this transient copy, never a session object.
        setting = (
            AutomationSetting(
                **{
                    column.key: getattr(stored, column.key)
                    for column in AutomationSetting.__table__.columns
                }
            )
            if stored
            else AutomationSetting(source=source, detail_daily_stage=50)
        )
    config = site_config(source)
    adaptive = config.detail_rate_policy == "adaptive"
    fixed_stages = _fixed_daily_stages(source)
    # Adaptive sites use short backoff locks (30 min / 60 min / next day).
    short_locks = adaptive
    if persist:
        _expire_permits(session, source, current)
    tail = aliased(RiskEvent)
    tail_id = (
        select(tail.id)
        .where(tail.source == source)
        .order_by(tail.occurred_at.desc(), tail.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    rows = session.execute(
        select(RiskEvent, tail_id)
        .where(
            RiskEvent.source == source,
            or_(RiskEvent.level > 0, RiskEvent.kind == "manual_override"),
        )
        .order_by(RiskEvent.occurred_at, RiskEvent.id)
    ).all()
    events = [row[0] for row in rows]
    last_event_id = rows[0][1] if rows else None
    last_override = next(
        (event for event in reversed(events) if event.kind == "manual_override"),
        None,
    )
    override_at = _utc(last_override.occurred_at) if last_override else None
    pending_brakes = [
        event
        for event in events
        if event.level > 0 and event.classification == "pending" and _is_brake_event(event)
    ]
    confirmation_required = config.brake_requires_confirmation and bool(pending_brakes)
    pending_event_id = pending_brakes[-1].id if pending_brakes else None
    effective_classifications = (
        {"confirmed_risk"} if config.brake_requires_confirmation else {"pending", "confirmed_risk"}
    )
    lock_events = [
        event
        for event in events
        if event.level > 0
        and event.classification in effective_classifications
        and (override_at is None or _utc(event.occurred_at) > override_at)
    ]
    active_locks = [
        (event, lock_end)
        for event in lock_events
        if (lock_end := _event_lock_end(event, short=short_locks)) is not None
        and lock_end > current
    ]
    active_event: RiskEvent | None = None
    locked_until: datetime | None = None
    if active_locks:
        active_event, locked_until = max(active_locks, key=lambda pair: pair[1])
    # Non-adaptive verification locks match JD (D-099); adaptive short locks stay unchanged.
    listing_locks: list[tuple[RiskEvent, datetime, str]] = []
    for event in lock_events:
        if event.level == 3:
            end = _event_lock_end(event)
            reason = "account_locked"
        elif event.kind == "rate_limit":
            end = _event_lock_end(event)
            reason = "rate_limit"
        elif event.kind == "verification":
            end = _event_lock_end(event, short=config.detail_rate_policy == "adaptive")
            reason = "recent_verification"
        else:
            end = None
            reason = "risk_lock"
        if end is not None and end > current:
            listing_locks.append((event, end, reason))
    listing_locked_until: datetime | None = None
    listing_lock_reason: str | None = None
    if listing_locks:
        _, listing_locked_until, listing_lock_reason = max(listing_locks, key=lambda item: item[1])
    if confirmation_required:
        listing_locked_until = None
        listing_lock_reason = "pending_confirmation"

    confirmed_events = [event for event in events if event.classification == "confirmed_risk"]
    latest_l2 = next((event for event in reversed(confirmed_events) if event.level == 2), None)
    latest_l3 = next((event for event in reversed(confirmed_events) if event.level == 3), None)
    reset_at = _event_lock_end(latest_l3, short=short_locks) if latest_l3 else None
    clean_streak = _clean_streak(session, source, current, reset_at, confirmed_events)
    base_cap = 60 if clean_streak >= 6 else 45 if clean_streak >= 3 else 30
    cap_multiplier = 1.0
    if latest_l2 is not None:
        l2_lock_end = _event_lock_end(latest_l2)
        if l2_lock_end is not None and l2_lock_end <= current < l2_lock_end + L2_PENALTY:
            cap_multiplier = 0.5
    daily_cap = max(1, int(base_cap * cap_multiplier))
    hourly_cap = config.detail_hourly_cap
    adaptive_rate: AdaptiveRate | None = None
    if adaptive:
        adaptive_rate = _adaptive_rate(
            session, source, setting, confirmed_events, current, persist=persist
        )
        daily_cap = NO_DAILY_CAP
        hourly_cap = adaptive_rate.rate
    elif fixed_stages:
        _apply_detail_ramp(session, source, setting, current, persist=persist)
        daily_cap = setting.detail_daily_stage
        hourly_cap = config.detail_hourly_cap

    timezone = _timezone(source)
    today_start, today_end = _local_bounds(source, current.astimezone(timezone).date())
    hour_start = current - timedelta(hours=1)
    hour_end = current + timedelta(microseconds=1)
    today_window = and_(
        InteractionEvent.occurred_at >= today_start, InteractionEvent.occurred_at < today_end
    )
    hour_window = and_(
        InteractionEvent.occurred_at >= hour_start, InteractionEvent.occurred_at < hour_end
    )
    slot = (
        or_(
            InteractionEvent.detail_trigger.in_(("auto", "manual", "unknown")),
            InteractionEvent.detail_trigger.is_(None),
        )
        if fixed_stages
        else True
    )

    def count_if(condition):
        return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)

    today_used, hour_used, total_today_used, legacy_day, legacy_hour, legacy_total = (
        session.execute(
            select(
                count_if(and_(today_window, slot)),
                count_if(and_(hour_window, slot)),
                count_if(today_window),
                count_if(and_(today_window, slot, InteractionEvent.risk_permit_id.is_(None))),
                count_if(and_(hour_window, slot, InteractionEvent.risk_permit_id.is_(None))),
                count_if(and_(today_window, InteractionEvent.risk_permit_id.is_(None))),
            ).where(
                InteractionEvent.source == source,
                InteractionEvent.event_type == "viewed_detail",
                or_(today_window, hour_window),
            )
        ).one()
    )
    today_reservation = and_(
        RiskPermit.reserved_at >= today_start, RiskPermit.reserved_at < today_end
    )
    hour_reservation = and_(RiskPermit.reserved_at >= hour_start, RiskPermit.reserved_at < hour_end)
    reserved = and_(
        RiskPermit.status == "reserved",
        RiskPermit.expires_at > current,
        RiskPermit.navigation_authorized_at.is_(None),
    )
    authorized = RiskPermit.navigation_authorized_at.is_not(None)
    day_authorized = and_(
        authorized,
        RiskPermit.navigation_authorized_at >= today_start,
        RiskPermit.navigation_authorized_at < today_end,
    )
    hour_authorized = and_(
        authorized,
        RiskPermit.navigation_authorized_at >= hour_start,
        RiskPermit.navigation_authorized_at < hour_end,
    )
    legacy_attempt = and_(
        RiskPermit.navigation_authorized_at.is_(None),
        or_(
            RiskPermit.status.in_(("attempted", "expired")),
            and_(RiskPermit.status == "reserved", RiskPermit.expires_at <= current),
        ),
    )
    today_reserved, hour_reserved, auth_day, auth_hour, legacy_attempts = session.execute(
        select(
            count_if(and_(reserved, today_reservation)),
            count_if(and_(reserved, hour_reservation)),
            count_if(day_authorized),
            count_if(hour_authorized),
            count_if(and_(legacy_attempt, hour_reservation)),
        ).where(
            RiskPermit.source == source,
            or_(today_reservation, hour_reservation, day_authorized, hour_authorized),
        )
    ).one()
    level = (
        active_event.level
        if active_event
        else (pending_brakes[-1].level if confirmation_required else 0)
    )
    if last_override is not None and last_event_id == last_override.id:
        level = 0
    return RiskState(
        source=source,
        level=level,
        locked_until=locked_until,
        listing_budget=project_listing_budget(session, source, current),
        listing_locked_until=listing_locked_until,
        listing_lock_reason=listing_lock_reason,
        confirmation_required=confirmation_required,
        pending_event_id=pending_event_id,
        cap_multiplier=cap_multiplier,
        daily_cap=daily_cap,
        hourly_cap=hourly_cap,
        today_used=today_used,
        hour_used=hour_used,
        today_reserved=today_reserved,
        hour_reserved=hour_reserved,
        clean_streak=clean_streak,
        detail_rate_policy=config.detail_rate_policy,
        min_interval_seconds=config.detail_min_interval_seconds if fixed_stages else 0,
        total_daily_cap=config.detail_total_daily_cap if fixed_stages else 0,
        total_today_used=total_today_used,
        adaptive_rate=adaptive,
        hourly_max=adaptive_rate.maximum if adaptive_rate else None,
        rate_changed_at=adaptive_rate.changed_at if adaptive_rate else None,
        next_ramp_at=adaptive_rate.next_ramp_at if adaptive_rate else None,
        ceiling_rate=adaptive_rate.ceiling_rate if adaptive_rate else None,
        ceiling_until=adaptive_rate.ceiling_until if adaptive_rate else None,
        execution_claim=execution_claim,
        effective_request_load={
            "day": legacy_day + auth_day + today_reserved,
            "hour": legacy_hour + auth_hour + hour_reserved + legacy_attempts,
            "totalDay": legacy_total + auth_day + today_reserved,
        },
    )


def _risk_context(session: Session, source: str, occurred_at: datetime) -> dict[str, int]:
    start = occurred_at - timedelta(hours=1)
    list_batches = int(
        session.scalar(
            select(func.count(ResultBatch.id))
            .join(SearchRun, SearchRun.id == ResultBatch.run_id)
            .where(
                SearchRun.source == source,
                ResultBatch.received_at >= start,
                ResultBatch.received_at <= occurred_at,
            )
        )
        or 0
    )
    details = _interaction_count(
        session,
        source,
        start,
        occurred_at + timedelta(microseconds=1),
    )
    return {"listBatches": list_batches, "details": details}


def record_risk_event(
    session: Session,
    *,
    source: str,
    kind: Literal["verification", "rate_limit", "forced_logout", "manual_override"],
    origin: Literal["detected", "user_reported", "imported"],
    occurred_at: datetime | None = None,
    detail: dict[str, Any] | None = None,
) -> RiskEventResult:
    observed_at = _utc(occurred_at or datetime.now(UTC))
    duplicate = session.scalar(
        select(RiskEvent)
        .where(
            RiskEvent.source == source,
            RiskEvent.kind == kind,
            RiskEvent.occurred_at >= observed_at - DEDUP_WINDOW,
            RiskEvent.occurred_at <= observed_at,
        )
        .order_by(RiskEvent.occurred_at.desc())
    )
    if duplicate is not None:
        return RiskEventResult(event=duplicate, created=False)

    if kind == "manual_override":
        level = 0
    elif kind == "forced_logout":
        level = 3
    elif kind == "rate_limit":
        level = 2
    else:
        prior_l1 = session.scalar(
            select(RiskEvent.id).where(
                RiskEvent.source == source,
                RiskEvent.kind == "verification",
                RiskEvent.level > 0,
                RiskEvent.classification == "confirmed_risk",
                RiskEvent.occurred_at >= observed_at - timedelta(days=7),
                RiskEvent.occurred_at < observed_at,
            )
        )
        level = 2 if prior_l1 is not None else 1
    event = RiskEvent(
        source=source,
        kind=kind,
        level=level,
        origin=origin,
        occurred_at=observed_at,
        detail_json=detail or {},
        context_json=_risk_context(session, source, observed_at),
        classification="benign" if kind == "manual_override" else "pending",
    )
    session.add(event)
    session.flush()
    if event.level > 0 and event.origin != "imported":
        from app.services.search_listing_pacing import remember_risk

        remember_risk(session, event, datetime.now(UTC))
    return RiskEventResult(event=event, created=True)


def _restore_stage_after_benign(session: Session, event: RiskEvent, at: datetime) -> None:
    """Give back the daily stage a now-benign event had reset (only if nothing else is open)."""

    stages = site_config(event.source).detail_daily_stages
    previous = (event.context_json or {}).get("stageBeforeReset")
    if previous not in stages:
        return
    setting = automation_setting(session, event.source)
    if setting.detail_daily_stage != stages[0]:
        return
    other_open = session.scalar(
        select(RiskEvent.id).where(
            RiskEvent.source == event.source,
            RiskEvent.level > 0,
            RiskEvent.id != event.id,
            RiskEvent.classification.in_(("pending", "confirmed_risk")),
            RiskEvent.occurred_at >= event.occurred_at,
        )
    )
    if other_open is not None:
        return
    setting.detail_daily_stage = previous
    setting.updated_at = at


def classify_risk_event(
    session: Session,
    *,
    event_id: int,
    classification: Literal["confirmed_risk", "benign"],
    note: str | None,
    classified_at: datetime | None = None,
) -> RiskEvent:
    event = session.get(RiskEvent, event_id)
    if event is None:
        raise ValueError("risk event does not exist")
    if event.level <= 0:
        raise ValueError("activity markers cannot be classified as risk")
    event.classification = classification
    event.classified_at = _utc(classified_at or datetime.now(UTC))
    event.user_note = note.strip() if note and note.strip() else None
    if classification == "benign" and _fixed_daily_stages(event.source):
        _restore_stage_after_benign(session, event, _utc(classified_at or datetime.now(UTC)))
    if classification == "confirmed_risk" and _fixed_daily_stages(event.source):
        setting = automation_setting(session, event.source)
        setting.detail_daily_stage = site_config(event.source).detail_daily_stages[0]
        setting.detail_stage_date = (
            _utc(classified_at or datetime.now(UTC))
            .astimezone(_timezone(event.source))
            .date()
            .isoformat()
        )
        setting.updated_at = _utc(classified_at or datetime.now(UTC))
    if classification == "confirmed_risk" and event.origin != "imported":
        from app.services.search_listing_pacing import remember_risk

        remember_risk(session, event, _utc(classified_at or datetime.now(UTC)))
    session.flush()
    return event


def _total_cap_reached(state: RiskState) -> bool:
    return state.total_daily_cap > 0 and state.total_today_used >= state.total_daily_cap


def reserve_permit(
    session: Session,
    *,
    source: str,
    owner_id: str,
    flow_run_id: int | None = None,
    task_run_id: int | None = None,
    now: datetime | None = None,
    execution_epoch: int | None = None,
    task_attempt: int | None = None,
    executor_owner_id: str | None = None,
    standalone_execution=None,
    source_job_id: str | None = None,
    detail_url: str | None = None,
) -> PermitDecision:
    current = _utc(now or datetime.now(UTC))
    with _permit_lock:
        state = risk_state(session, source, current)
        quota_state = (
            replace(state, total_today_used=state.effective_request_load["totalDay"])
            if _fixed_daily_stages(source)
            else state
        )
        standalone = standalone_execution is not None
        detail_path = None
        if standalone:
            from app.services.search_execution_models import ExecutionConflict
            from app.services.standalone_jd import validate_target

            try:
                _, _, detail_path = validate_target(
                    session, standalone_execution, source_job_id, detail_url
                )
            except ExecutionConflict as error:
                return PermitDecision(False, str(error), None, None, state)
        elif state.execution_claim and state.execution_claim["status"] in {
            "flow_pending",
            "jd_starting",
            "jd_running",
            "jd_waiting",
            "revoking",
        }:
            return PermitDecision(False, "execution_conflict", None, None, state)
        active_flow = (
            None
            if standalone
            else session.scalar(
                select(FlowRun).where(
                    FlowRun.site == source,
                    FlowRun.status.in_(("pending", "running", "waiting", "paused", "blocked")),
                )
            )
        )
        requested_flow = session.get(FlowRun, flow_run_id) if flow_run_id else None
        v2_flow = next(
            (
                flow
                for flow in (active_flow, requested_flow)
                if flow and (flow.stats_json or {}).get("schemaVersion") == 2
            ),
            None,
        )
        if v2_flow is not None:
            from app.services.search_execution import execution_task
            from app.services.search_execution_models import ExecutionConflict

            try:
                if flow_run_id != v2_flow.id:
                    raise ExecutionConflict("missing run binding")
                task = execution_task(
                    session, v2_flow, task_run_id, execution_epoch, executor_owner_id, task_attempt
                )
                if task.kind != "jd":
                    raise ExecutionConflict("JD task required")
            except ExecutionConflict:
                return PermitDecision(False, "stale_execution", None, None, state)
            from app.services.search_jd import pending_ids

            if not pending_ids(session, v2_flow):
                return PermitDecision(False, "queue_exhausted", None, None, state)
        fixed_stages = _fixed_daily_stages(source)
        if fixed_stages and not standalone:
            if flow_run_id is None or task_run_id is None:
                return PermitDecision(False, "flow_active", None, None, state)
            flow_ready, flow_reason = _detail_flow_ready(
                session,
                source,
                current,
                flow_run_id=flow_run_id,
                task_run_id=task_run_id,
            )
            if not flow_ready:
                return PermitDecision(False, flow_reason, None, None, state)
            if _total_cap_reached(quota_state):
                timezone = _timezone(source)
                tomorrow = current.astimezone(timezone).date() + timedelta(days=1)
                retry_at = datetime.combine(tomorrow, time.min, timezone).astimezone(UTC)
                return PermitDecision(False, "total_cap", None, retry_at, state)
        if state.confirmation_required:
            return PermitDecision(False, "pending_confirmation", None, None, state)
        if state.locked_until is not None:
            return PermitDecision(False, "locked", None, state.locked_until, state)
        if standalone and state.listing_locked_until is not None:
            return PermitDecision(False, "locked", None, state.listing_locked_until, state)
        if standalone and fixed_stages and _total_cap_reached(quota_state):
            tomorrow = current.astimezone(_timezone(source)).date() + timedelta(days=1)
            return PermitDecision(
                False,
                "total_cap",
                None,
                datetime.combine(tomorrow, time.min, _timezone(source)).astimezone(UTC),
                state,
            )
        if (
            fixed_stages
            and state.effective_request_load["day"] >= state.daily_cap
            or not fixed_stages
            and not state.adaptive_rate
            and state.today_used + state.today_reserved >= state.daily_cap
        ):
            timezone = _timezone(source)
            tomorrow = current.astimezone(timezone).date() + timedelta(days=1)
            retry_at = datetime.combine(tomorrow, time.min, timezone).astimezone(UTC)
            return PermitDecision(False, "daily_cap", None, retry_at, state)
        if state.effective_request_load["hour"] >= state.hourly_cap:
            oldest_detail = session.scalar(
                select(InteractionEvent.occurred_at)
                .where(
                    InteractionEvent.source == source,
                    InteractionEvent.event_type == "viewed_detail",
                    InteractionEvent.occurred_at >= current - timedelta(hours=1),
                )
                .order_by(InteractionEvent.occurred_at)
                .limit(1)
            )
            oldest_permit = session.scalar(
                select(RiskPermit.expires_at)
                .where(
                    RiskPermit.source == source,
                    RiskPermit.status == "reserved",
                    RiskPermit.expires_at > current,
                )
                .order_by(RiskPermit.expires_at)
                .limit(1)
            )
            retries = []
            if oldest_detail is not None:
                retries.append(_utc(oldest_detail) + timedelta(hours=1))
            if oldest_permit is not None:
                retries.append(_utc(oldest_permit))
            retry_at = min(retries) if retries else current + timedelta(minutes=1)
            return PermitDecision(False, "hourly_cap", None, retry_at, state)
        if fixed_stages:
            latest_attempt = _latest_detail_attempt(session, source)
            min_interval = timedelta(seconds=state.min_interval_seconds)
            if latest_attempt is not None and current < latest_attempt + min_interval:
                return PermitDecision(
                    False,
                    "min_interval",
                    None,
                    latest_attempt + min_interval,
                    state,
                )
        permit = RiskPermit(
            id=str(uuid4()),
            source=source,
            owner_id=owner_id,
            reserved_at=current,
            expires_at=current + PERMIT_TTL,
            status="reserved",
            execution_claim_id=str(standalone_execution.session_id) if standalone else None,
            execution_epoch=standalone_execution.execution_epoch if standalone else None,
            executor_owner_id=str(standalone_execution.executor_owner_id) if standalone else None,
            candidate_policy=standalone_execution.candidate_policy if standalone else None,
            source_job_id=source_job_id if standalone else None,
            detail_path=detail_path,
        )
        session.add(permit)
        session.flush()
        refreshed = risk_state(session, source, current)
        return PermitDecision(True, None, permit.id, None, refreshed)


def consume_permit(
    session: Session,
    permit_id: str | None,
    *,
    source: str,
    now: datetime,
) -> bool:
    if not permit_id:
        return False
    permit = session.get(RiskPermit, permit_id)
    if (
        permit is None
        or permit.source != source
        or permit.status not in {"reserved", "attempted", "expired"}
    ):
        return False
    if permit.status == "expired" and permit.navigation_authorized_at is None:
        return False
    if permit.status == "reserved" and _utc(permit.expires_at) < _utc(now):
        permit.status = "expired"
        return False
    permit.status = "consumed"
    permit.consumed_at = _utc(now)
    return True


def cancel_permit(session: Session, permit_id: str | None, *, source: str) -> bool:
    if not permit_id:
        return False
    return (
        session.execute(
            update(RiskPermit)
            .where(
                RiskPermit.id == permit_id,
                RiskPermit.source == source,
                RiskPermit.status == "reserved",
                RiskPermit.navigation_authorized_at.is_(None),
            )
            .values(status="cancelled")
        ).rowcount
        == 1
    )
