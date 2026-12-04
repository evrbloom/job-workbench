"""Single parameter lookup for (site, city, direction, canonical term, scope)."""

from dataclasses import dataclass
from math import ceil
from typing import Literal

from app.config_bundle import ConfigBundle, config_bundle
from app.services.unit_configuration import checked_values, unit_parameters


@dataclass(frozen=True)
class UnitValues:
    depth: int
    max_items: int | None
    take_ratio: float
    plan_max_items: int | None = None


def ratio_item_cap(
    take_ratio: float, search_cap: int, platform_total: int | None, explicit_cap: int | None = None
) -> int:
    total = (
        search_cap
        if platform_total is None
        else (min(platform_total, search_cap) if search_cap else platform_total)
    )
    cap = ceil(take_ratio * total)
    return min(cap, explicit_cap) if explicit_cap else cap


def resolve_unit_values(
    source: str,
    canonical_term: str,
    *,
    city_key: str | None = None,
    direction: str = "",
    scope: Literal["regular", "full"] = "regular",
    priority: str = "p2",
    track: str = "main",
    platform_total: int | None = None,
    max_items: int | None = None,
    take_ratio: float = 1.0,
    search_cap: int | None = None,
    bundle: ConfigBundle | None = None,
) -> UnitValues:
    values_bundle = bundle or config_bundle()
    values = values_bundle.raw["unit_values.toml"]
    city_key = city_key or values_bundle.site_scope(source).primary_city
    cap = values_bundle.resolved_sites[source]["search_cap"] if search_cap is None else search_cap
    if scope == "full":
        site = values_bundle.resolved_sites[source]
        limit = cap if site["listing_mode"] == "scroll" and cap > 0 else None
        return UnitValues(cap, limit, 1.0)
    if scope != "regular":
        raise ValueError(f"unknown collection scope: {scope}")
    parameters = unit_parameters(values, source, city_key, direction, canonical_term, priority)
    checked_values(parameters, f"{source}/{city_key}/{direction}/{canonical_term}", cap)
    depth = parameters.get("core_depth") or 0
    if max_items is not None and (type(max_items) is not int or max_items < 0):
        raise ValueError("max_items must be non-negative")
    if type(take_ratio) not in (float, int) or not 0 < take_ratio <= 1:
        raise ValueError("invalid take_ratio")
    ratio = min(take_ratio, float(parameters.get("take_ratio", 1.0)))
    configured = [v for v in (max_items, parameters.get("max_items")) if v]
    plan_caps = [*configured, *([depth] if priority in {"p0", "p1"} and depth else [])]
    caps = [*configured, *([depth] if depth else [])]
    if ratio < 1 and (cap or platform_total is not None):
        caps.append(ratio_item_cap(ratio, cap, platform_total))
    return UnitValues(
        depth, min(caps) if caps else None, ratio, min(plan_caps) if plan_caps else None
    )
