"""One V2 compiler/task constructor. History never selects or skips work here."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from app.config_bundle import ConfigBundle, config_bundle
from app.search_configuration import PRIORITY_ORDER, resolve_search_configuration
from app.services.search_filters import normalized_filters
from app.services.search_models import (
    DirectionRequirement,
    PlanSnapshot,
    PlanTask,
    ProtocolSnapshot,
    SearchIdentity,
    Selection,
    SplitOption,
    UnboundedDepth,
    depth,
    digest,
    join_depth,
)
from app.services.unit_configuration import (
    checked_values,
    unit_parameters,
    validate_unit_configuration,
)
from app.sources.coverage_policy import experience_refines_parent


def build_task(
    *,
    source: str,
    city_key: str,
    query: str,
    requirements: tuple[DirectionRequirement, ...],
    order_path: tuple[int, ...],
    filters: dict[str, str | tuple[str, ...]] | None = None,
    split_path: tuple[str, ...] = (),
    bundle: ConfigBundle | None = None,
) -> PlanTask:
    """Construct both roots and dynamic slices from verified protocol facts."""
    current = bundle or config_bundle()
    site = current.resolved_sites[source]
    if not site["enabled"] or city_key not in current.site_scope(source).cities:
        raise ValueError(f"unknown enabled source/city: {source}/{city_key}")
    raw_site = current.raw["sites.toml"]["sites"][source]
    protocol = current.raw["protocols.toml"]["protocols"][raw_site["protocol"]]
    filters = dict(filters or {})
    # Only observed native filters are constructible. Unknown query parameters
    # (including tokens/signatures) cannot enter a stored identity or URL.
    allowed = {
        protocol["experience_param"]: set(
            protocol.get("observed_filters", {}).get("experience", {}).values()
        )
    }
    if set(filters) - set(allowed):
        raise ValueError("unverified search filter parameter")
    normalized = normalized_filters(source, filters)
    for key, value in normalized.items():
        values = value if isinstance(value, tuple) else (value,)
        if len(values) != 1 or any(type(v) is not str or v not in allowed[key] for v in values):
            raise ValueError(f"unverified search filter: {key}")
    static = dict(protocol["search_static_params"])
    sort = static.pop("sortFlag", "default")
    identity = SearchIdentity(
        source=source,
        search_page=protocol["search_base_url"],
        city_key=city_key,
        city_code=current.site_scope(source).cities[city_key].code,
        query=query,
        filters=normalized,
        sort=sort,
        static_params=static,
    )
    params: dict[str, Any] = {
        protocol["city_param"]: identity.city_code,
        protocol["query_param"]: query,
        **static,
        **(normalized if protocol["experience_url_filter"] else {}),
    }
    if sort != "default":
        params["sortFlag"] = sort
    return PlanTask(
        identity=identity,
        direction_requirements=requirements,
        target=join_depth(tuple(item.resolved_depth for item in requirements)),
        segment_limit=protocol["search_cap"] or None,
        order_path=order_path,
        split_path=split_path,
        url=f"{identity.search_page}?{urlencode(params, doseq=True)}",
    )


def merge_tasks(tasks: tuple[PlanTask, ...]) -> tuple[PlanTask, ...]:
    """Exact physical identity only; never merge merely similar query strings."""
    result: dict[str, PlanTask] = {}
    for task in tasks:
        previous = result.get(task.identity.key)
        if previous is None:
            result[task.identity.key] = task
            continue
        requirements = previous.direction_requirements + task.direction_requirements
        result[task.identity.key] = PlanTask(
            **{
                **previous.model_dump(by_alias=False),
                "direction_requirements": requirements,
                "target": join_depth(tuple(item.resolved_depth for item in requirements)),
                "order_path": min(previous.order_path, task.order_path),
            },
        )
    return tuple(sorted(result.values(), key=lambda task: task.order_path))


def compile_selection(selection: Selection, *, bundle: ConfigBundle | None = None) -> PlanSnapshot:
    current = bundle or config_bundle()
    vocabulary = resolve_search_configuration(current.raw)
    source = selection.source
    if source not in vocabulary["sources"]:
        raise ValueError(f"disabled source: {source}")
    scope_cities = current.site_scope(source).cities
    if set(selection.cities) - set(scope_cities):
        raise ValueError(f"unknown enabled city: {source}")
    profile = current.raw["profile.toml"]
    if set(selection.directions) - set(profile["direction_order"]):
        raise ValueError("unknown direction")
    cities = tuple(key for key in scope_cities if key in selection.cities)
    directions = tuple(key for key in profile["direction_order"] if key in selection.directions)
    preset = current.raw["run_plans.toml"]["presets"][selection.preset]
    scope = preset["scope"]
    validate_unit_configuration(
        current.raw["unit_values.toml"],
        caps={s: current.resolved_sites[s]["search_cap"] for s in vocabulary["sources"]},
        terms={term for group in vocabulary["groups"] for term in group["terms"]},
        directions=set(profile["direction_order"]),
        cities={s: set(current.site_scope(s).cities) for s in vocabulary["sources"]},
    )
    site = current.resolved_sites[source]
    units = current.raw["unit_values.toml"]
    aliases = profile.get("aliases", {}).get(source, {})
    candidates: list[PlanTask] = []
    for city_index, city in enumerate(cities):
        for priority_index, priority in enumerate(PRIORITY_ORDER):
            if priority not in preset["priorities"]:
                continue
            for direction_index, direction in enumerate(directions):
                for term_index, term in enumerate(profile["directions"][direction][priority]):
                    parameters = unit_parameters(units, source, city, direction, term, priority)
                    checked_values(
                        parameters, f"{source}/{city}/{direction}/{term}", site["search_cap"]
                    )
                    constraints = [parameters.get("core_depth"), parameters.get("max_items")]
                    configured = depth(
                        min(v for v in constraints if v) if any(constraints) else None
                    )
                    requested = UnboundedDepth() if scope == "full" else configured
                    requirement = DirectionRequirement(
                        direction=direction,
                        canonical_term=term,
                        priority=priority,
                        scope=scope,
                        configured_depth=configured,
                        requested_depth=requested,
                        resolved_depth=requested,
                        take_ratio=1 if scope == "full" else parameters.get("take_ratio", 1),
                    )
                    candidates.append(
                        build_task(
                            source=source,
                            city_key=city,
                            query=aliases.get(term, term),
                            requirements=(requirement,),
                            order_path=(city_index, priority_index, direction_index, term_index),
                            bundle=current,
                        )
                    )
    roots = merge_tasks(tuple(candidates))
    protocol = ProtocolSnapshot(
        batch_size=site["batch_size"],
        search_cap=site["search_cap"],
        listing_mode=site["listing_mode"],
        split_mode=site["split_mode"] if site["split_mode"] in {"url", "filter_click"} else "none",
        split_options=tuple(
            SplitOption(
                param=site["experience_param"],
                value=value,
                label=label,
                refines=experience_refines_parent(source, value),
            )
            for label, value in site["observed_filters"].get("experience", {}).items()
        ),
    )
    jd_policy = (
        "none"
        if site["jd_strategy"] != "detail_queue"
        else "recent_only"
        if scope == "full"
        else "recent_with_site_backlog"
    )
    effective = {
        "selection": {
            "source": source,
            "cities": cities,
            "directions": directions,
            "preset": selection.preset,
        },
        "roots": [root.model_dump(mode="json") for root in roots],
        "protocol": protocol.model_dump(mode="json"),
        "jdPolicy": jd_policy,
    }
    return PlanSnapshot(
        source=source,
        preset=selection.preset,
        scope=scope,
        cities=cities,
        directions=directions,
        config_digest=digest(effective),
        roots=roots,
        jd_policy=jd_policy,
        protocol=protocol,
    )
