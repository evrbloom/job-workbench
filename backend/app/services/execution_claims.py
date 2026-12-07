"""Site arbitration. Every mutating caller owns one BEGIN IMMEDIATE transaction."""

from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import select

from app.models.job import RiskPermit, SiteExecutionClaim
from app.services.search_execution_models import ExecutionConflict
from app.services.search_models import digest

OPEN_CLAIMS = ("flow_pending", "jd_starting", "jd_running", "jd_waiting", "revoking")


def open_claim(session, source):
    return session.scalar(
        select(SiteExecutionClaim).where(
            SiteExecutionClaim.site == source, SiteExecutionClaim.status.in_(OPEN_CLAIMS)
        )
    )


def summary(claim):
    if claim is None:
        return None

    def local(value):
        return (
            (value.replace(tzinfo=UTC) if value.tzinfo is None else value).astimezone().isoformat()
            if value
            else None
        )

    return {
        "site": claim.site,
        "sessionId": claim.claim_id,
        "kind": claim.kind,
        "executorOwnerId": claim.executor_owner_id,
        "executionEpoch": claim.execution_epoch,
        "candidatePolicy": claim.candidate_policy,
        "status": claim.status,
        "stopReason": claim.stop_reason,
        "flowRequestId": claim.flow_request_id,
        "revokedAt": local(claim.revoked_at),
        "releasedAt": local(claim.released_at),
    }


def start_hash(request):
    return digest(
        {
            **request.model_dump(mode="json"),
            "cities": sorted(request.cities),
            "directions": sorted(request.directions),
        }
    )


def flow_intent(session, request, *, cancel=False):
    key = str(request.request_id)
    hashed = start_hash(request)
    claim = session.scalar(
        select(SiteExecutionClaim).where(SiteExecutionClaim.flow_request_id == key)
    )
    if claim:
        if claim.request_hash != hashed:
            raise ExecutionConflict("idempotency_mismatch")
        if cancel and claim.status == "flow_pending":
            claim.status, claim.stop_reason = "cancelled", "user_stop"
            claim.released_at = claim.updated_at = datetime.now(UTC)
        return claim
    if not cancel and open_claim(session, request.source):
        raise ExecutionConflict("execution_conflict")
    from app.models.job import FlowRun

    existing = session.scalar(select(FlowRun).where(FlowRun.start_request_id == key))
    claim = SiteExecutionClaim(
        claim_id=str(uuid4()),
        site=request.source,
        kind="flow_start_intent",
        executor_owner_id=str(request.executor_owner_id),
        execution_epoch=1,
        status="cancelled" if cancel else "confirmed" if existing else "flow_pending",
        flow_request_id=key,
        request_hash=hashed,
        expected_flow_run_id=request.expected_current_run_id,
        confirmed_flow_run_id=existing.id if existing else None,
        released_at=datetime.now(UTC) if cancel or existing else None,
    )
    session.add(claim)
    session.flush()
    return claim


def admit_flow(session, source, request=None):
    claim = open_claim(session, source)
    if request is not None:
        intent = session.scalar(
            select(SiteExecutionClaim).where(
                SiteExecutionClaim.flow_request_id == str(request.request_id)
            )
        )
        if intent:
            if intent.request_hash != start_hash(request):
                raise ExecutionConflict("idempotency_mismatch")
            if intent.status not in {"flow_pending", "confirmed"}:
                raise ExecutionConflict("pending_start_unresolved")
        if claim and claim is intent:
            return intent
    if claim:
        raise ExecutionConflict(
            "handoff_incomplete" if claim.status == "revoking" else "execution_conflict"
        )
    return None


def match_identity(claim, identity, *, revoked=False):
    return bool(
        claim
        and claim.kind == "standalone_jd"
        and claim.site == identity.site
        and claim.claim_id == str(identity.session_id)
        and claim.executor_owner_id == str(identity.executor_owner_id)
        and claim.candidate_policy == identity.candidate_policy
        and (
            claim.execution_epoch == identity.execution_epoch
            or revoked
            and claim.revoked_at is not None
            and claim.execution_epoch == identity.execution_epoch + 1
        )
    )


def require_identity(session, identity, *, statuses=("jd_running",), revoked=False):
    if not revoked and identity.candidate_policy != "site_standalone_v2":
        raise ExecutionConflict("stale_execution")
    claim = session.scalar(
        select(SiteExecutionClaim).where(SiteExecutionClaim.claim_id == str(identity.session_id))
    )
    if not match_identity(claim, identity, revoked=revoked) or claim.status not in statuses:
        raise ExecutionConflict("stale_execution")
    return claim


def revoke(session, claim, reason):
    if claim.status not in OPEN_CLAIMS:
        return claim
    if claim.revoked_at is None:
        claim.execution_epoch += 1
        claim.revoked_at = datetime.now(UTC)
    claim.status = "revoking"
    if claim.stop_reason != "risk_confirmation" or reason == "risk_confirmation":
        claim.stop_reason = reason
    claim.updated_at = datetime.now(UTC)
    session.flush()
    return claim


def release(session, claim):
    if session.scalar(
        select(RiskPermit.id)
        .where(
            RiskPermit.execution_claim_id == claim.claim_id,
            RiskPermit.status == "reserved",
            RiskPermit.navigation_authorized_at.is_(None),
        )
        .limit(1)
    ):
        raise ExecutionConflict("handoff_incomplete")
    claim.status = (
        "completed"
        if claim.stop_reason == "page_done"
        else "failed"
        if claim.stop_reason == "failed"
        else "revoked"
    )
    claim.released_at = claim.updated_at = datetime.now(UTC)
    session.flush()
    return claim
