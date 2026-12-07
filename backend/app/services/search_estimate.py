"""Read-only list estimates for the exact compiled plan; no completion reuse."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import ceil, floor, inf, isfinite
from typing import Literal

from pydantic import Field, field_serializer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config_bundle import ConfigBundle, config_bundle
from app.models.job import SearchRun, TaskRun
from app.services.search_models import Depth, PlanModel, PlanSnapshot, PlanTask


class JdEstimate(PlanModel):
    pending: int | None = Field(ge=0)
    estimated_hours: float | None = Field(ge=0)


class Estimate(PlanModel):
    lower_hours: float = Field(ge=0)
    upper_hours: float | None = Field(ge=0)
    base_lower_hours: float = Field(ge=0)
    base_upper_hours: float | None = Field(ge=0)
    unknown_split_roots: int = Field(ge=0)
    confidence: Literal["low", "medium"]
    as_of: datetime
    jd: JdEstimate
    warnings: tuple[str, ...]

    @field_serializer("as_of")
    def local_time(self, value: datetime) -> str:
        return value.astimezone().isoformat()


@dataclass(frozen=True)
class TimingEvidence:
    """Validated local observations supplied by the execution consumer, if any.

    No such ready/scroll telemetry exists in the legacy executor. Absence stays
    unknown rather than inventing a navigation wait or batch-to-scroll ratio.
    """

    ready_seconds: tuple[float, ...] = ()
    scroll_actions_per_batch: tuple[float, ...] = ()
    current_interval_seconds: float = 0

    def __post_init__(self) -> None:
        values = (
            *self.ready_seconds,
            *self.scroll_actions_per_batch,
            self.current_interval_seconds,
        )
        if any(value < 0 or not isfinite(value) for value in values):
            raise ValueError("timing evidence must be finite and non-negative")


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def recent_totals(session: Session, plan: PlanSnapshot, now: datetime) -> dict[str, int]:
    """Only a proven V2 full identity/attempt can supply an estimate total.

    Legacy filters omit sort/static verification, so they are not silently
    promoted into comparable evidence. History is optional, never a skip rule.
    """
    wanted = {task.identity.key: task.identity for task in plan.roots}
    result: dict[str, int] = {}
    rows = session.execute(
        select(SearchRun, TaskRun)
        .join(TaskRun, TaskRun.id == SearchRun.task_run_id)
        .where(
            SearchRun.source == plan.source,
            SearchRun.started_at >= _aware(now) - timedelta(days=14),
            SearchRun.started_at <= _aware(now),
        )
        .order_by(SearchRun.started_at.desc(), SearchRun.id.desc())
    )
    for run, task in rows:
        checkpoint = task.checkpoint_json or {}
        progress = checkpoint.get("progress", {})
        candidate = checkpoint.get("plan", {}).get("identity")
        if not isinstance(candidate, dict) or checkpoint.get("schemaVersion") != 2:
            continue
        from app.services.search_models import canonical_json

        key = canonical_json(candidate)
        identity = wanted.get(key)
        if identity is None or key in result:
            continue
        if (
            run.status not in {"running", "complete", "truncated"}
            or run.execution_epoch is None
            or run.task_attempt is None
            or run.task_attempt != progress.get("attempt")
            or progress.get("filterApplied") is not True
            or run.id != progress.get("searchRunId")
            or run.source != task.site
            or run.term != identity.query
            or run.city_code != identity.city_code
            or run.filters_json != identity.model_dump(mode="json")["filters"]
        ):
            continue
        totals = [
            value for value in (run.res_count, run.total_count) if value is not None and value >= 0
        ]
        if totals:
            result[key] = max(totals)
    return result


def _quantile(values: tuple[float, ...], fraction: float, *, upper: bool = False) -> float:
    items = sorted(values)
    index = (ceil if upper else floor)((len(items) - 1) * fraction)
    return items[index]


def _items(target: Depth) -> float:
    return target.items if target.kind == "items" else inf


def _pages(task: PlanTask, total: int | None, batch: int, *, upper: bool) -> int | None:
    cap = task.segment_limit or inf
    observed = total if total is not None else (cap if upper else 0)
    # Ratios apply to each original direction before the target join. Full
    # always has ratio 1; unknown evidence never writes back into the snapshot.
    requirements = [
        min(_items(item.resolved_depth), ceil(item.take_ratio * min(observed, cap)))
        if observed != inf
        else _items(item.resolved_depth)
        for item in task.direction_requirements
    ]
    count = min(max(requirements), cap, observed)
    return None if count == inf else max(1, ceil(count / batch))


def _duration(
    pages: list[int], *, interval: float, ready: float, factor: float, site: dict
) -> float:
    """Greedy time line includes minute/hour action and navigation window gates."""
    now = 0.0
    actions: list[float] = []
    navigations: list[float] = []

    def act(navigation: bool = False) -> None:
        nonlocal now
        if actions:
            now = max(now, actions[-1] + site["action_min_interval_seconds"])
        for history, limit, window in [
            (actions, site["action_max_per_minute"], 60),
            (actions, site["action_max_per_hour"], 3600),
            (navigations, site["max_navigations_per_10min"] if navigation else 0, 600),
        ]:
            if limit > 0 and len(history) >= limit:
                now = max(now, history[-limit] + window)
        actions.append(now)
        if navigation:
            navigations.append(now)

    for index, count in enumerate(pages):
        if index:
            now += site["term_switch_seconds"]
        act(navigation=True)
        now += ready
        for _ in range(ceil((count - 1) * factor)):
            now += interval
            act()
    return now


def estimate_plan(
    session: Session,
    plan: PlanSnapshot,
    *,
    now: datetime | None = None,
    bundle: ConfigBundle | None = None,
    timing: TimingEvidence | None = None,
    jd_pending: int | None = None,
) -> Estimate:
    current = now or datetime.now(UTC)
    site = (bundle or config_bundle()).resolved_sites[plan.source]
    evidence = timing or TimingEvidence()
    totals = recent_totals(session, plan, current)
    low = [
        _pages(task, totals.get(task.identity.key), plan.protocol.batch_size, upper=False)
        for task in plan.roots
    ]
    high = [
        _pages(task, totals.get(task.identity.key), plan.protocol.batch_size, upper=True)
        for task in plan.roots
    ]
    fastest = max(site["listing_interval_min_seconds"], site["action_min_interval_seconds"])
    slowest = max(
        fastest, site["listing_interval_start_seconds"], evidence.current_interval_seconds
    )
    waits = evidence.ready_seconds
    scrolls = evidence.scroll_actions_per_batch
    is_scroll = plan.protocol.listing_mode == "scroll"
    factor_lo = _quantile(scrolls, 0.25) if is_scroll and scrolls else 1
    factor_hi = _quantile(scrolls, 0.9, upper=True) if is_scroll and scrolls else 1
    lower = (
        _duration(
            [int(p) for p in low],
            interval=fastest,
            ready=_quantile(waits, 0.25) if waits else 0,
            factor=factor_lo,
            site=site,
        )
        / 3600
    )
    known_upper = (
        all(value is not None for value in high)
        and bool(waits)
        and (bool(scrolls) or not is_scroll)
    )
    base_upper = (
        _duration(
            [int(p) for p in high],
            interval=slowest,
            ready=_quantile(waits, 0.9, upper=True),
            factor=factor_hi,
            site=site,
        )
        / 3600
        if known_upper
        else None
    )
    # No historical total can rule out a cap on this new attempt. Treat every
    # naturally bounded root with native split capability as uncertain up front.
    unknown_split = sum(
        plan.protocol.split_mode != "none"
        and task.segment_limit is not None
        and any(item.resolved_depth.kind == "unbounded" for item in task.direction_requirements)
        and (plan.scope == "full" or site["split_scope"] != "census")
        for task in plan.roots
    )
    warnings = []
    if not waits:
        warnings.append("navigation_ready_wait_unknown")
    if is_scroll and not scrolls:
        warnings.append("scroll_actions_per_batch_unknown")
    if unknown_split:
        warnings.append("dynamic_split_increment_unknown")
    if len(totals) < len(plan.roots):
        warnings.append("same_identity_total_unknown")
    if lower > 48 or (base_upper is not None and base_upper > 48):
        warnings.append("consider_smaller_selection_over_48h")
    return Estimate(
        lower_hours=lower,
        upper_hours=None if unknown_split else base_upper,
        base_lower_hours=lower,
        base_upper_hours=base_upper,
        unknown_split_roots=unknown_split,
        confidence="medium" if known_upper and len(totals) == len(plan.roots) else "low",
        as_of=current.astimezone(),
        jd=JdEstimate(pending=jd_pending, estimated_hours=None),
        warnings=tuple(warnings),
    )
