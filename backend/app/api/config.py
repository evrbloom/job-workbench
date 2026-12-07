from __future__ import annotations

from fastapi import APIRouter

from app.schemas import ApiModel
from app.services.scope import scope_service

router = APIRouter(prefix="/api/config", tags=["config"])


class LocationOptionRead(ApiModel):
    key: str
    label: str
    kind: str


class ScopeConfigRead(ApiModel):
    locations: list[LocationOptionRead]


@router.get("/scope", response_model=ScopeConfigRead)
def scope_config() -> ScopeConfigRead:
    return ScopeConfigRead(
        locations=[
            LocationOptionRead.model_validate(option, from_attributes=True)
            for option in scope_service.location_options()
        ]
    )
