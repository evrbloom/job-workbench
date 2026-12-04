from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.db import get_session
from app.schemas import CaptureBatchRequest, CaptureBatchResult
from app.services.capture_ingest import ingest_captures

router = APIRouter(prefix="/api/captures", tags=["captures"])
SessionDep = Annotated[Session, Depends(get_session)]


@router.post("", response_model=CaptureBatchResult)
def capture_batch(request: CaptureBatchRequest, session: SessionDep) -> CaptureBatchResult:
    return ingest_captures(session, request)
