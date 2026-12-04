"""Per-term list and JD coverage, using the selected site's configured search cap."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.job import Job, SearchObservation, SearchRun
from app.services.detail_quality import MIN_DETAIL_LENGTH
from app.services.search_filters import normalized_filters as normalize_site_filters
from app.sources.config import site_config
from app.sources.coverage_policy import experience_label, experience_options
from app.sources.types import DEFAULT_DETAIL_QUEUE_SOURCE, DEFAULT_SOURCE, SiteSource

COVERAGE_TARGET = 0.95


@dataclass
class SliceCoverage:
    filters: dict[str, Any]
    label: str | None
    status: str
    res_count: int | None
    unique_jobs: int
    truncated: bool


@dataclass
class TermCoverage:
    source: SiteSource
    term: str
    city_code: str | None
    platform_total: int | None
    unique_jobs: int
    with_jd: int
    coverage: float | None
    needs_split: bool
    complete: bool
    slices: list[SliceCoverage] = field(default_factory=list)
    experience_done: list[str] = field(default_factory=list)
    experience_remaining: list[str] = field(default_factory=list)
    # Slices still capped at 300: split them again by a second filter (salary).
    truncated_slices: list[str] = field(default_factory=list)


def normalized_filters(filters: dict[str, Any] | None) -> dict[str, Any]:
    """Backward-compatible helper for the site's historical Liepin coverage tests."""

    return normalize_site_filters(DEFAULT_DETAIL_QUEUE_SOURCE, filters)


def _filters_key(filters: dict[str, Any]) -> str:
    return json.dumps(filters, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _job_ids(session: Session, run_ids: list[int]) -> set[int]:
    if not run_ids:
        return set()
    return set(
        session.scalars(
            select(SearchObservation.job_id).where(SearchObservation.run_id.in_(run_ids)).distinct()
        )
    )


def term_coverage(
    session: Session,
    term: str,
    city_code: str | None = None,
    *,
    source: SiteSource = DEFAULT_SOURCE,
    days: int = 4,
    now: datetime | None = None,
) -> TermCoverage:
    wanted = term.strip().casefold()
    platform_cap = site_config(source).search_cap
    since = (now or datetime.now(UTC)) - timedelta(days=days)
    runs = [
        run
        for run in session.scalars(
            select(SearchRun)
            .where(SearchRun.source == source, SearchRun.status != "superseded")
            .order_by(SearchRun.id)
        )
        if run.term
        and run.term.strip().casefold() == wanted
        and (city_code is None or run.city_code == city_code)
        and _aware(run.started_at) >= since
    ]

    base_runs = [run for run in runs if not normalize_site_filters(source, run.filters_json)]
    platform_total = max((run.res_count or 0 for run in base_runs), default=0) or None
    complete_runs = [run for run in runs if run.status == "complete"]
    all_job_ids = _job_ids(session, [run.id for run in complete_runs])
    with_jd = 0
    if all_job_ids:
        descriptions = session.scalars(select(Job.description).where(Job.id.in_(all_job_ids)))
        with_jd = sum(1 for text in descriptions if text and len(text.strip()) >= MIN_DETAIL_LENGTH)

    grouped: dict[str, list[SearchRun]] = {}
    for run in runs:
        filters = normalize_site_filters(source, run.filters_json)
        if filters:
            grouped.setdefault(_filters_key(filters), []).append(run)

    slices: list[SliceCoverage] = []
    experience_done: set[str] = set()
    truncated_slices: list[str] = []
    for key, slice_runs in grouped.items():
        filters = json.loads(key)
        completed_slice_runs = [run for run in slice_runs if run.status == "complete"]
        counted_slice_runs = completed_slice_runs or slice_runs
        job_ids = _job_ids(session, [run.id for run in counted_slice_runs])
        res_count = max((run.res_count or 0 for run in slice_runs), default=0) or None
        statuses = {run.status for run in slice_runs}
        status = "complete" if completed_slice_runs else min(statuses)
        truncated = any(run.truncated for run in slice_runs) or bool(
            platform_cap > 0 and res_count and res_count > platform_cap and len(job_ids) < res_count
        )
        label = experience_label(source, filters, session, job_ids)
        slices.append(
            SliceCoverage(
                filters=filters,
                label=label,
                status=status,
                res_count=res_count,
                unique_jobs=len(job_ids),
                truncated=truncated,
            )
        )
        # The platform displays 在校生 and 应届生 as separate filters even though
        # job rows may collapse both to 在校/应届. Never mark both complete from
        # one observed slice; only an exact UI label can complete an option.
        options = experience_options(source)
        if label in options and status == "complete" and not truncated:
            experience_done.add(label)
        if truncated:
            truncated_slices.append(label or _filters_key(filters))

    options = experience_options(source)
    coverage = len(all_job_ids) / platform_total if platform_total else None
    base_truncated = any(run.truncated for run in base_runs)
    cap_hit = bool(platform_cap > 0 and platform_total and platform_total >= platform_cap)
    slices_complete = bool(options) and all(option in experience_done for option in options)
    # Liepin reports the cap itself (800), not the real total. In that exact-cap
    # case only completing every experience slice can prove coverage. Platforms
    # that report a real total above their cap can still use the union ratio.
    total_is_capped = bool(platform_cap > 0 and platform_total == platform_cap)
    complete = (
        slices_complete if total_is_capped else coverage is not None and coverage >= COVERAGE_TARGET
    )
    needs_split = bool(base_truncated or cap_hit) and not complete
    return TermCoverage(
        source=source,
        term=term.strip(),
        city_code=city_code,
        platform_total=platform_total,
        unique_jobs=len(all_job_ids),
        with_jd=with_jd,
        coverage=coverage,
        needs_split=needs_split,
        complete=complete,
        slices=slices,
        experience_done=[option for option in options if option in experience_done],
        experience_remaining=[option for option in options if option not in experience_done],
        truncated_slices=truncated_slices,
    )


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
