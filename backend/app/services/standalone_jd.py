"""Revocable standalone site execution and target-bound navigation receipts."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.models.job import Job, RiskPermit, SiteExecutionClaim
from app.services import execution_claims as claims
from app.services.search_execution_models import ExecutionConflict
from app.services.search_models import digest
from app.sources.config import site_config
from app.sources.detail_ids import captured_detail_job_ids, validate_standalone_detail_url


def aware(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def check_capability(source):
    config = site_config(source)
    if not config.automation_enabled or config.jd_strategy == "disabled":
        raise ExecutionConflict("automation_disabled")
    if config.jd_strategy == "in_list":
        raise ExecutionConflict("jd_backfill_not_supported_in_list")


def check_risk(session, source):
    from app.services.risk import project_risk_state

    check_capability(source)
    state = project_risk_state(session, source)
    if state.confirmation_required:
        raise ExecutionConflict("risk_confirmation")
    if state.locked_until or state.listing_locked_until:
        raise ExecutionConflict("risk_locked")
    return state


def start(session, request):
    source = request.source
    check_capability(source)
    hashed = digest(request.model_dump(mode="json"))
    existing = session.scalar(
        select(SiteExecutionClaim).where(SiteExecutionClaim.claim_id == str(request.session_id))
    )
    if existing:
        if existing.request_hash != hashed:
            raise ExecutionConflict("idempotency_mismatch")
        return existing
    if claims.open_claim(session, source):
        raise ExecutionConflict("execution_conflict")
    from app.services.search_execution import current_run, is_v2

    flow = current_run(session, source, open_only=True)
    if (flow.id if flow else None) != request.expected_current_run_id or (
        flow.execution_epoch if flow else None
    ) != request.expected_current_epoch:
        raise ExecutionConflict("flow_snapshot_changed")
    if flow:
        if not is_v2(flow) or flow.status != "paused":
            raise ExecutionConflict("flow_state_not_allowed")
        if flow.stop_reason not in {"listing_daily_cap", "user_pause"}:
            raise ExecutionConflict("flow_pause_reason_not_allowed")
    check_risk(session, source)
    claim = SiteExecutionClaim(
        claim_id=str(request.session_id),
        site=source,
        kind="standalone_jd",
        executor_owner_id=str(request.executor_owner_id),
        execution_epoch=1,
        candidate_policy=request.candidate_policy,
        request_hash=hashed,
        status="jd_starting",
        expected_flow_run_id=request.expected_current_run_id,
        expected_flow_epoch=request.expected_current_epoch,
    )
    session.add(claim)
    session.flush()
    return claim


def validate_target(session, identity, source_job_id, detail_url, *, candidate=True):
    claim = claims.require_identity(session, identity)
    source = identity.site
    check_capability(source)
    path = validate_standalone_detail_url(source, source_job_id, detail_url)
    job = session.scalar(
        select(Job).where(Job.source == source, Job.source_job_id == source_job_id)
    )
    if job is None or job.canonical_url != detail_url:
        raise ExecutionConflict("invalid_target")
    if candidate:
        from app.services.standalone_candidates import standalone_candidates

        if not standalone_candidates(session, source, target=source_job_id, limit=1)["items"]:
            raise ExecutionConflict("queue_exhausted")
    return claim, job, path


def permit_matches(permit, identity, job_id, path):
    return bool(
        permit
        and permit.source == identity.site
        and permit.execution_claim_id == str(identity.session_id)
        and permit.execution_epoch == identity.execution_epoch
        and permit.executor_owner_id == str(identity.executor_owner_id)
        and permit.candidate_policy == identity.candidate_policy
        and permit.source_job_id == job_id
        and permit.detail_path == path
    )


def authorize(session, permit_id, request):
    from app.services.risk import _local_bounds, _timezone

    identity = request.standalone_execution
    _, _, path = validate_target(session, identity, request.source_job_id, request.detail_url)
    source = identity.site
    state = check_risk(session, source)
    permit = session.get(RiskPermit, permit_id)
    now = datetime.now(UTC)
    if not permit_matches(permit, identity, request.source_job_id, path):
        raise ExecutionConflict("stale_execution")
    if permit.navigation_authorized_at is not None:
        return {"authorizationCreated": False, "reason": "already_authorized"}
    day, end = _local_bounds(source, now.astimezone(_timezone(source)).date())
    if (
        permit.status != "reserved"
        or aware(permit.expires_at) <= now
        or not day <= aware(permit.reserved_at) < end
    ):
        raise ExecutionConflict("permit_expired")
    # Recheck shared budgets excluding this reservation; no second reservation.
    load = state.effective_request_load
    if (
        load["hour"] > state.hourly_cap
        or site_config(source).detail_rate_policy == "fixed_stages"
        and (load["day"] > state.daily_cap or load["totalDay"] > state.total_daily_cap)
    ):
        raise ExecutionConflict("permit_budget_changed")
    latest = session.scalar(
        select(RiskPermit.reserved_at)
        .where(
            RiskPermit.source == source,
            RiskPermit.id != permit_id,
            RiskPermit.status.in_(("reserved", "attempted", "expired", "consumed")),
        )
        .order_by(RiskPermit.reserved_at.desc())
        .limit(1)
    )
    if (
        state.min_interval_seconds > 0
        and latest
        and aware(latest) + timedelta(seconds=state.min_interval_seconds) > now
    ):
        raise ExecutionConflict("min_interval")
    permit.status = "attempted"
    permit.navigation_authorized_at = now
    session.flush()
    return {"authorizationCreated": True, "reason": None}


def authority(session, identity, job_id, detail_url, permit_id=None):
    # Pure GET. Preflight without a permit is valid, final perform requires one.
    _, _, path = validate_target(session, identity, job_id, detail_url, candidate=False)
    source = identity.site
    check_risk(session, source)
    if permit_id:
        permit = session.get(RiskPermit, permit_id)
        now = datetime.now(UTC)
        if (
            not permit_matches(permit, identity, job_id, path)
            or permit.status != "attempted"
            or permit.navigation_authorized_at is None
            or aware(permit.expires_at) <= now
            or aware(permit.navigation_authorized_at)
            .astimezone(ZoneInfo(site_config(source).timezone))
            .date()
            != now.astimezone(ZoneInfo(site_config(source).timezone)).date()
        ):
            raise ExecutionConflict("stale_execution")
    config = site_config(source)
    return {
        "valid": True,
        "policy": {
            "minIntervalSeconds": config.action_min_interval_seconds,
            "maxPerMinute": config.action_max_per_minute,
            "maxPerHour": config.action_max_per_hour,
            "termSwitchSeconds": config.term_switch_seconds,
            "maxNavigationsPer10min": config.max_navigations_per_10min,
        },
    }


def capture_authorized(session, capture):
    identity = capture.standalone_execution
    permit = session.get(RiskPermit, capture.permit_id) if capture.permit_id else None
    if identity is None or permit is None:
        return False
    try:
        path = validate_standalone_detail_url(
            capture.source, permit.source_job_id, capture.page_url
        )
    except ValueError:
        return False
    captured_ids = captured_detail_job_ids(capture.source, capture.endpoint_key, capture.body, path)
    return bool(
        identity
        and permit
        and identity.candidate_policy == "site_standalone_v2"
        and permit_matches(permit, identity, permit.source_job_id, path)
        and permit.source_job_id in captured_ids
        and permit.navigation_authorized_at is not None
        and permit.status in {"attempted", "expired", "consumed"}
        and aware(permit.navigation_authorized_at)
        <= aware(capture.received_at)
        <= aware(permit.expires_at)
    )
