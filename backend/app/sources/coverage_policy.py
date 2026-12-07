from __future__ import annotations

from collections.abc import Callable
from math import ceil
from typing import TYPE_CHECKING, Any

from sqlalchemy.orm import Session

from app.sources.boss.coverage_policy import EXPERIENCE_OPTIONS as BOSS_EXPERIENCE_OPTIONS
from app.sources.boss.coverage_policy import experience_label as boss_experience_label
from app.sources.liepin.coverage_policy import EXPERIENCE_OPTIONS as LIEPIN_EXPERIENCE_OPTIONS
from app.sources.liepin.coverage_policy import experience_label as liepin_experience_label
from app.sources.liepin.coverage_policy import normalize_filters as normalize_liepin_filters
from app.sources.types import SiteSource

if TYPE_CHECKING:
    from app.models.job import TaskRun
    from app.services.search_execution_models import ListCheckpoint, RunStats

ExperienceLabel = Callable[[dict[str, Any], Session, set[int]], str | None]

_EXPERIENCE_OPTIONS: dict[SiteSource, tuple[str, ...]] = {
    "boss": BOSS_EXPERIENCE_OPTIONS,
    "liepin": LIEPIN_EXPERIENCE_OPTIONS,
}
_EXPERIENCE_LABELS: dict[SiteSource, ExperienceLabel] = {
    "boss": boss_experience_label,
    "liepin": liepin_experience_label,
}


def normalize_filters(source: SiteSource, filters: dict[str, Any]) -> dict[str, Any]:
    if source == "liepin":
        return normalize_liepin_filters(filters)
    return filters


def experience_options(source: SiteSource) -> tuple[str, ...]:
    return _EXPERIENCE_OPTIONS.get(source, ())


def experience_label(
    source: SiteSource,
    filters: dict[str, Any],
    session: Session,
    job_ids: set[int],
) -> str | None:
    resolver = _EXPERIENCE_LABELS.get(source)
    return resolver(filters, session, job_ids) if resolver else None


def experience_refines_parent(source: str, value: str) -> bool:
    # D-098: BOSS's verified "经验不限" is not a strict subspace.
    return not (source == "boss" and value == "101")


def boss_cap_window(task: TaskRun, cp: ListCheckpoint, stats: RunStats) -> bool:
    """Frozen BOSS regular window only; callers must verify API end evidence."""
    p = cp.progress
    return bool(
        task.site == "boss"
        and stats.snapshot.scope == "regular"
        and p.filter_applied is True
        and p.valid_prefix_items > 0
        and cp.plan.segment_limit
        and p.platform_total is not None
        and p.platform_total >= cp.plan.segment_limit
        and p.valid_prefix_pages >= ceil(cp.plan.segment_limit / stats.snapshot.protocol.batch_size)
    )
