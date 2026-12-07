from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_session
from app.models.job import RiskEvent
from app.schemas import (
    HourlyLimitInput,
    RiskClassificationInput,
    RiskEventInput,
    RiskEventRead,
    RiskEventResultRead,
    RiskPermitInput,
    RiskPermitRead,
    RiskStateRead,
)
from app.services.risk import (
    block_flow_for_risk_brake,
    classify_risk_event,
    project_risk_state,
    record_risk_event,
    reserve_permit,
    risk_state,
    update_hourly_max,
)
from app.sources.types import DEFAULT_SOURCE, SiteSource

router = APIRouter(prefix="/api/risk", tags=["risk"])
SessionDep = Annotated[Session, Depends(get_session)]


def _state_read(session: Session, source: str) -> RiskStateRead:
    state = risk_state(session, source)
    # Persist an adaptive-rate change computed while reading the state.
    session.commit()
    return RiskStateRead.model_validate(asdict(state))


def _event_read(event: RiskEvent) -> RiskEventRead:
    detail = event.detail_json or {}
    raw_code = detail.get("code")
    try:
        code = int(raw_code) if raw_code is not None else None
    except (TypeError, ValueError):
        code = None
    raw_path = detail.get("pagePath") or detail.get("path")
    path = str(raw_path).split("?", 1)[0][:500] if raw_path else None
    return RiskEventRead(
        id=event.id,
        source=event.source,  # type: ignore[arg-type]
        kind=event.kind,
        level=event.level,
        origin=event.origin,
        occurred_at=event.occurred_at,
        classification=event.classification,  # type: ignore[arg-type]
        classified_at=event.classified_at,
        user_note=event.user_note,
        code=code,
        path=path,
    )


@router.get("/state", response_model=RiskStateRead)
def get_risk_state(session: SessionDep, source: SiteSource = DEFAULT_SOURCE) -> RiskStateRead:
    return RiskStateRead.model_validate(asdict(project_risk_state(session, source)))


@router.put("/hourly", response_model=RiskStateRead)
def put_hourly_limit(request: HourlyLimitInput, session: SessionDep) -> RiskStateRead:
    try:
        update_hourly_max(session, source=request.source, hourly_max=request.hourly_max)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return _state_read(session, request.source)


@router.post("/events", response_model=RiskEventResultRead)
def create_risk_event(request: RiskEventInput, session: SessionDep) -> RiskEventResultRead:
    result = record_risk_event(
        session,
        source=request.source,
        kind=request.kind,
        origin="user_reported",
        detail=request.detail,
    )
    block_flow_for_risk_brake(
        session,
        source=request.source,
        event=result.event,
    )
    session.commit()
    return RiskEventResultRead(
        id=result.event.id,
        created=result.created,
        level=result.event.level,
        state=_state_read(session, request.source),
    )


@router.get("/events", response_model=list[RiskEventRead])
def list_risk_events(
    session: SessionDep,
    source: SiteSource | None = None,
    classification: str | None = Query(default=None, pattern="^(pending|confirmed_risk|benign)$"),
    limit: int = Query(default=100, ge=1, le=500),
) -> list[RiskEventRead]:
    statement = select(RiskEvent).where(RiskEvent.level > 0)
    if source is not None:
        statement = statement.where(RiskEvent.source == source)
    if classification is not None:
        statement = statement.where(RiskEvent.classification == classification)
    events = session.scalars(
        statement.order_by(RiskEvent.occurred_at.desc(), RiskEvent.id.desc()).limit(limit)
    )
    return [_event_read(event) for event in events]


@router.put("/events/{event_id}/classification", response_model=RiskEventRead)
def put_risk_classification(
    event_id: int,
    request: RiskClassificationInput,
    session: SessionDep,
) -> RiskEventRead:
    try:
        event = classify_risk_event(
            session,
            event_id=event_id,
            classification=request.classification,
            note=request.note,
        )
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    session.commit()
    return _event_read(event)


@router.post("/permit", response_model=RiskPermitRead)
def create_risk_permit(request: RiskPermitInput, session: SessionDep) -> RiskPermitRead:
    from app.api.search_execution import command

    decision = command(
        session,
        lambda: reserve_permit(
            session,
            source=request.source,
            owner_id=request.owner_id,
            flow_run_id=request.flow_run_id,
            task_run_id=request.task_run_id,
            execution_epoch=request.execution_epoch,
            task_attempt=request.task_attempt,
            executor_owner_id=str(request.executor_owner_id) if request.executor_owner_id else None,
            standalone_execution=request.standalone_execution,
            source_job_id=request.source_job_id,
            detail_url=request.detail_url,
        ),
    )
    return RiskPermitRead.model_validate(asdict(decision))
