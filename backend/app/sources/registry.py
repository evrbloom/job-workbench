from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from typing import Any, cast

from sqlalchemy.orm import Session

from app.models.job import Job
from app.sources.boss.lifecycle import (
    apply_pending_detail_lifecycle as apply_pending_boss_detail_lifecycle,
)
from app.sources.boss.parser import PARSER_VERSION as BOSS_PARSER_VERSION
from app.sources.boss.parser import extract_posted_at as extract_boss_posted_at
from app.sources.boss.parser import parse_capture as parse_boss_capture
from app.sources.config import site_config
from app.sources.job51.parser import PARSER_VERSION as JOB51_PARSER_VERSION
from app.sources.job51.parser import extract_posted_at as extract_job51_posted_at
from app.sources.job51.parser import parse_capture as parse_job51_capture
from app.sources.liepin.parser import PARSER_VERSION as LIEPIN_PARSER_VERSION
from app.sources.liepin.parser import extract_posted_at as extract_liepin_posted_at
from app.sources.liepin.parser import parse_capture as parse_liepin_capture
from app.sources.types import ParsedCapture, SiteSource

Parser = Callable[[str, dict[str, Any] | list[Any], datetime], ParsedCapture]
PostedAtExtractor = Callable[[dict[str, Any]], datetime | None]
PendingDetailLifecycleApplier = Callable[[Session, Job], bool]

_PARSERS: dict[SiteSource, tuple[str, Parser]] = {
    "boss": (BOSS_PARSER_VERSION, parse_boss_capture),
    "job51": (JOB51_PARSER_VERSION, parse_job51_capture),
    "liepin": (LIEPIN_PARSER_VERSION, parse_liepin_capture),
}

_POSTED_AT_EXTRACTORS: dict[SiteSource, PostedAtExtractor] = {
    "boss": extract_boss_posted_at,
    "job51": extract_job51_posted_at,
    "liepin": extract_liepin_posted_at,
}

_PENDING_DETAIL_LIFECYCLE_APPLIERS: dict[SiteSource, PendingDetailLifecycleApplier] = {
    "boss": apply_pending_boss_detail_lifecycle,
}


def parser_version(source: SiteSource) -> str:
    registered = _PARSERS.get(source)
    return registered[0] if registered else f"{source}-unregistered"


def parse_capture(
    source: SiteSource,
    endpoint_key: str,
    body: dict[str, Any] | list[Any],
    received_at: datetime,
) -> ParsedCapture:
    try:
        parser = _PARSERS[source][1]
    except KeyError as error:
        raise ValueError(f"no parser registered for source: {source}") from error
    parsed = parser(endpoint_key, body, received_at)
    if endpoint_key != "search" or parsed.res_count is not None:
        return parsed
    value: Any = body
    for part in site_config(source).total_field_path:
        if not part:
            return parsed
        if not isinstance(value, dict):
            return parsed
        value = value.get(part)
    return replace(parsed, res_count=value if isinstance(value, int) else None)


def registered_parser_sources() -> frozenset[SiteSource]:
    return frozenset(_PARSERS)


def extract_posted_at(source: SiteSource, raw_item: dict[str, Any]) -> datetime | None:
    extractor = _POSTED_AT_EXTRACTORS.get(source)
    return extractor(raw_item) if extractor else None


def apply_pending_detail_lifecycle(session: Session, job: Job) -> bool:
    applier = _PENDING_DETAIL_LIFECYCLE_APPLIERS.get(cast(SiteSource, job.source))
    return applier(session, job) if applier else False
