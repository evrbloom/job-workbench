from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.search_execution import command
from app.db import get_session
from app.models.job import RiskPermit, SiteExecutionClaim
from app.schemas import StandaloneExecution
from app.services import execution_claims as claims
from app.services import standalone_jd as jd
from app.services.risk import cancel_permit
from app.services.search_execution_models import ExecutionConflict
from app.services.standalone_candidates import standalone_candidates
from app.services.standalone_jd_models import (
    ExecutionCommand,
    NavigationTarget,
    ReleaseExecution,
    RevokeExecution,
    StartExecution,
    WaitExecution,
)
from app.sources.config import site_config
from app.sources.types import SiteSource

router = APIRouter(tags=["jd-executions"])
SessionDep = Annotated[Session, Depends(get_session)]


@router.post("/api/jd-executions/start")
def start(request: StartExecution, session: SessionDep):
    return claims.summary(command(session, lambda: jd.start(session, request)))


@router.get("/api/jd-executions/{session_id}")
def get_execution(session_id: UUID, session: SessionDep):
    claim = session.scalar(
        select(SiteExecutionClaim).where(SiteExecutionClaim.claim_id == str(session_id))
    )
    if claim is None:
        raise HTTPException(404, "execution unavailable")
    return claims.summary(claim)


@router.get("/api/jd-executions/{session_id}/permits")
def permits(session_id: UUID, session: SessionDep):
    return [
        {
            "permitId": permit.id,
            "sourceJobId": permit.source_job_id,
            "detailUrl": "https://www."
            + site_config(permit.source).domains[0]
            + permit.detail_path,
            "status": permit.status,
            "authorized": permit.navigation_authorized_at is not None,
        }
        for permit in session.scalars(
            select(RiskPermit).where(RiskPermit.execution_claim_id == str(session_id))
        )
    ]


def transition(session, session_id, request, action):
    if str(request.standalone_execution.session_id) != str(session_id):
        raise ValueError("session path mismatch")
    identity = request.standalone_execution
    if action in {"revoke", "release"}:
        claim = claims.require_identity(
            session,
            identity,
            statuses=(
                "jd_starting",
                "jd_running",
                "jd_waiting",
                "revoking",
                "completed",
                "revoked",
                "failed",
            ),
            revoked=True,
        )
        if action == "revoke":
            return claims.revoke(session, claim, request.reason)
        if claim.status in {"completed", "revoked", "failed"}:
            return claim
        if claim.status != "revoking" or identity.execution_epoch != claim.execution_epoch:
            raise ExecutionConflict("handoff_incomplete")
        return claims.release(session, claim)
    claim = claims.require_identity(
        session, identity, statuses=("jd_starting", "jd_running", "jd_waiting")
    )
    if action == "activate":
        if claim.status not in {"jd_starting", "jd_running"}:
            raise ExecutionConflict("stale_execution")
        jd.check_risk(session, identity.site)
        claim.status = "jd_running"
    elif action == "wait":
        if claim.status not in {"jd_running", "jd_waiting"}:
            raise ExecutionConflict("stale_execution")
        claim.status, claim.stop_reason = "jd_waiting", request.reason
    else:
        if claim.status not in {"jd_running", "jd_waiting"}:
            raise ExecutionConflict("stale_execution")
        jd.check_risk(session, identity.site)
        claim.status, claim.stop_reason = "jd_running", None
    session.flush()
    return claim


@router.post("/api/jd-executions/{session_id}/activate")
def activate(session_id: UUID, request: ExecutionCommand, session: SessionDep):
    return claims.summary(
        command(session, lambda: transition(session, session_id, request, "activate"))
    )


@router.post("/api/jd-executions/{session_id}/wait")
def wait(session_id: UUID, request: WaitExecution, session: SessionDep):
    return claims.summary(
        command(session, lambda: transition(session, session_id, request, "wait"))
    )


@router.post("/api/jd-executions/{session_id}/wake")
def wake(session_id: UUID, request: ExecutionCommand, session: SessionDep):
    return claims.summary(
        command(session, lambda: transition(session, session_id, request, "wake"))
    )


@router.post("/api/jd-executions/{session_id}/revoke")
def revoke(session_id: UUID, request: RevokeExecution, session: SessionDep):
    return claims.summary(
        command(session, lambda: transition(session, session_id, request, "revoke"))
    )


@router.post("/api/jd-executions/{session_id}/release")
def release(session_id: UUID, request: ReleaseExecution, session: SessionDep):
    return claims.summary(
        command(session, lambda: transition(session, session_id, request, "release"))
    )


def read_identity(session_id, owner, epoch, policy, site):
    return StandaloneExecution(
        site=site,
        session_id=session_id,
        executor_owner_id=owner,
        execution_epoch=epoch,
        candidate_policy=policy,
    )


@router.get("/api/jd-executions/{session_id}/candidates")
def candidates(
    session_id: UUID,
    session: SessionDep,
    executor_owner_id: Annotated[UUID, Query(alias="executorOwnerId")],
    execution_epoch: Annotated[int, Query(alias="executionEpoch", ge=1)],
    candidate_policy: Annotated[
        str, Query(alias="candidatePolicy", pattern="^site_standalone_v2$")
    ],
    site: SiteSource,
    limit: Annotated[int, Query(ge=1, le=1000)] = 50,
    exclude: Annotated[list[str] | None, Query()] = None,
):
    try:
        jd.check_capability(site)
        claims.require_identity(
            session,
            read_identity(session_id, executor_owner_id, execution_epoch, candidate_policy, site),
            statuses=("jd_starting", "jd_running", "jd_waiting"),
        )
    except ExecutionConflict as error:
        raise HTTPException(409, str(error)) from error
    return standalone_candidates(session, site, limit=limit, exclude=exclude or ())


@router.get("/api/jd-executions/{session_id}/authority")
def authority(
    session_id: UUID,
    session: SessionDep,
    executor_owner_id: Annotated[UUID, Query(alias="executorOwnerId")],
    execution_epoch: Annotated[int, Query(alias="executionEpoch", ge=1)],
    candidate_policy: Annotated[
        str, Query(alias="candidatePolicy", pattern="^site_standalone_v2$")
    ],
    site: SiteSource,
    source_job_id: Annotated[str, Query(alias="sourceJobId")],
    detail_url: Annotated[str, Query(alias="detailUrl")],
    permit_id: Annotated[str | None, Query(alias="permitId")] = None,
):
    try:
        return jd.authority(
            session,
            read_identity(session_id, executor_owner_id, execution_epoch, candidate_policy, site),
            source_job_id,
            detail_url,
            permit_id,
        )
    except ExecutionConflict as error:
        raise HTTPException(409, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@router.post("/api/risk/permits/{permit_id}/authorize-navigation")
def authorize(permit_id: UUID, request: NavigationTarget, session: SessionDep):
    return command(session, lambda: jd.authorize(session, str(permit_id), request))


@router.post("/api/risk/permits/{permit_id}/cancel")
def cancel(permit_id: UUID, request: NavigationTarget, session: SessionDep):
    def work():
        from app.sources.detail_ids import validate_standalone_detail_url

        path = validate_standalone_detail_url(
            request.standalone_execution.site, request.source_job_id, request.detail_url
        )
        permit = session.get(RiskPermit, str(permit_id))
        if not jd.permit_matches(permit, request.standalone_execution, request.source_job_id, path):
            raise ExecutionConflict("stale_execution")
        return {
            "cancelled": cancel_permit(
                session, str(permit_id), source=request.standalone_execution.site
            )
        }

    return command(session, work)
