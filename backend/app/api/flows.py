from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api import search_execution as v2_api
from app.db import get_session
from app.models.job import FlowRun, SiteExecutionClaim
from app.services import search_execution as v2
from app.services.listing_budget import ListingAdmission, listing_admission
from app.services.search_execution_models import (
    PauseRequest,
    ResumeRequest,
    StartRequest,
    TaskEvent,
)
from app.services.search_models import Selection
from app.sources.types import SiteSource

router = APIRouter(prefix="/api/flows", tags=["flows"])
SessionDep = Annotated[Session, Depends(get_session)]


@router.post("/start-intents")
def post_start_intent(request: StartRequest, session: SessionDep):
    from app.services.execution_claims import flow_intent, summary

    return summary(v2_api.command(session, lambda: flow_intent(session, request)))


@router.post("/start-intents/cancel")
def cancel_start_intent(request: StartRequest, session: SessionDep):
    from app.services.execution_claims import flow_intent, summary

    return summary(v2_api.command(session, lambda: flow_intent(session, request, cancel=True)))


@router.get("/start-intents/{request_id}")
def get_start_intent(request_id: UUID, session: SessionDep):
    from app.services.execution_claims import summary

    return summary(
        session.scalar(
            select(SiteExecutionClaim).where(SiteExecutionClaim.flow_request_id == str(request_id))
        )
    )


@router.get("/current")
def get_current_flow(source: Annotated[SiteSource, Query()], session: SessionDep) -> dict[str, Any]:
    return v2_api.status(session, source)


@router.post("/start")
def post_start_flow(request: StartRequest, session: SessionDep) -> dict[str, Any]:
    flow = v2_api.command(session, lambda: v2.start(session, request))
    return v2_api.status(session, request.source, flow)


@router.post("/{flow_id}/tasks/{task_id}")
def post_task_update(
    flow_id: int, task_id: int, request: TaskEvent, session: SessionDep
) -> dict[str, Any]:
    from app.services.search_execution_facts import update

    def work() -> FlowRun:
        flow = v2.require_run(session, flow_id)
        update(session, flow, task_id, request)
        return flow

    flow = v2_api.command(session, work)
    return v2_api.status(session, flow.site, flow)


@router.post("/{flow_id}/notifications/claim")
def post_claim_notification(flow_id: int, session: SessionDep) -> dict[str, bool]:
    claimed = v2_api.command(session, lambda: v2.claim_notification(session, flow_id))
    return {"claimed": claimed}


@router.post("/preview")
def post_preview(request: Selection, session: SessionDep) -> dict[str, Any]:
    try:
        return v2_api.preview(session, request)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@router.post("/{flow_id}/pause")
def post_pause(flow_id: int, request: PauseRequest, session: SessionDep) -> dict[str, Any]:
    flow = v2_api.command(session, lambda: v2.pause(session, flow_id, request))
    return v2_api.status(session, flow.site, flow)


@router.post("/{flow_id}/resume")
def post_resume(flow_id: int, request: ResumeRequest, session: SessionDep) -> dict[str, Any]:
    flow = v2_api.command(session, lambda: v2.resume(session, flow_id, request))
    return v2_api.status(session, flow.site, flow)


@router.get("/{flow_id}")
def get_history(flow_id: int, session: SessionDep) -> dict[str, Any]:
    flow = session.get(FlowRun, flow_id)
    if flow is None:
        raise HTTPException(404, "run unavailable")
    if v2.is_v2(flow):
        return v2_api.status(session, flow.site, flow)
    return {
        "id": flow.id,
        "name": flow.flow,
        "site": flow.site,
        "status": flow.status,
        "startedAt": flow.started_at,
        "endedAt": flow.ended_at,
        "readOnly": True,
        "stats": flow.stats_json,
    }


@router.post("/{flow_id}/listing-admission")
def post_listing_admission(
    flow_id: int, request: ListingAdmission, session: SessionDep
) -> dict[str, Any]:
    def work():
        flow = v2.require_run(session, flow_id)
        allowed, reason = listing_admission(session, flow, request)
        return flow, allowed, reason

    flow, allowed, reason = v2_api.command(session, work)
    status = v2_api.status(session, flow.site, flow)
    return {
        "allowed": allowed,
        "reason": reason,
        "listingBudget": status["listingBudget"],
        "status": status,
    }
