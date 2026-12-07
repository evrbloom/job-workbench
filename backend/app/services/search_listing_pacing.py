"""V2 listing pacing writes. No GET path imports or mutates this state."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.models.job import FlowRun
from app.services.adaptive_pacing import backoff_for_risk, ramp_toward_faster, risk_memory_boundary
from app.services.search_execution_models import RunStats
from app.sources.config import site_config


def aware(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def active_memory(raw, now):
    until = raw.get("listingRiskMemoryUntil")
    if until and aware(until) > now:
        return int(raw.get("listingRiskFloorSeconds", 0)), aware(until)
    return 0, None


def clean_observation(flow, before_pages, after_pages, now):
    if after_pages <= before_pages:
        return
    config = site_config(flow.site)
    stats = RunStats.model_validate(flow.stats_json)
    safety = stats.metrics.safety
    raw = safety.model_dump(mode="json")
    floor, until = active_memory(raw, now)
    pages = safety.listing_clean_pages + 1  # one accepted batch, at most one page
    changed_at = aware(safety.listing_rate_changed_at)
    interval = safety.listing_interval_seconds
    if pages >= config.listing_clean_pages and now - changed_at >= timedelta(
        minutes=config.listing_clean_minutes
    ):
        interval = ramp_toward_faster(
            interval,
            fastest=max(config.listing_interval_min_seconds, config.action_min_interval_seconds),
            step=config.listing_interval_step_seconds,
            faster_when_higher=False,
            memory_boundary=floor or None,
        )
        pages, changed_at = 0, now
    safety = safety.model_copy(
        update={
            "listing_interval_seconds": interval,
            "listing_clean_pages": pages,
            "listing_rate_changed_at": changed_at,
            "listing_risk_floor_seconds": floor,
            "listing_risk_memory_until": until,
        }
    )
    flow.stats_json = stats.model_copy(
        update={"metrics": stats.metrics.model_copy(update={"safety": safety})}
    ).model_dump(mode="json")


def remember_risk(session, event, now):
    """Receipt is persisted with the risk transaction; repeated classify is inert.

    Pending BOSS brakes immediately, but only explicit confirmation penalizes
    its pacing. Sites without confirmation remember at signal ingestion.
    """
    config = site_config(event.source)
    if config.brake_requires_confirmation and event.classification != "confirmed_risk":
        return
    histories = list(
        session.scalars(
            select(FlowRun).where(FlowRun.site == event.source).order_by(FlowRun.id.desc())
        )
    )
    receipt = f"listing-risk:{event.id}"
    if not histories or any(
        receipt in (f.stats_json or {}).get("settlements", {}) for f in histories
    ):
        return
    flow = histories[0]
    v2 = (flow.stats_json or {}).get("schemaVersion") == 2
    original = flow.stats_json or {}
    raw = dict(original.get("metrics", {}).get("safety", {}) if v2 else original)
    floor, until = active_memory(raw, now)
    trigger = int(raw.get("listingIntervalSeconds", 0)) or config.listing_interval_start_seconds
    limit = max(config.listing_interval_min_seconds, config.action_min_interval_seconds)
    interval = backoff_for_risk(
        trigger,
        safer_limit=limit,
        kind=event.kind,
        faster_when_higher=False,
        verification_multiplier=config.listing_verification_backoff_multiplier,
        hard_multiplier=config.listing_rate_limit_backoff_multiplier,
    )
    event_until = aware(event.occurred_at) + timedelta(hours=config.listing_risk_memory_hours)
    if event_until > now:
        floor = max(
            floor,
            risk_memory_boundary(
                trigger,
                step=config.listing_interval_step_seconds,
                safer_limit=limit,
                faster_when_higher=False,
            ),
        )
        until = max(until, event_until) if until else event_until
    raw.update(
        listingIntervalSeconds=max(interval, floor),
        listingCleanPages=0,
        listingRateChangedAt=now.isoformat(),
        listingRiskFloorSeconds=floor,
        listingRiskMemoryUntil=until.isoformat() if until else None,
    )
    settlements = {**original.get("settlements", {}), receipt: now.isoformat()}
    if v2:
        flow.stats_json = {
            **original,
            "metrics": {**original["metrics"], "safety": raw},
            "settlements": settlements,
        }
    else:
        flow.stats_json = {**raw, "settlements": settlements}
