"""Strict V2 profile/preset validation and read-only vocabulary projection."""

from __future__ import annotations

from typing import Any

PRIORITY_ORDER = ("p0", "p1", "p2", "spare")
PRIORITIES = set(PRIORITY_ORDER)
TIERS = {"p0": "core", "p1": "standard", "p2": "standard", "spare": "peripheral"}


def checked_table(value: object, allowed: set[str], context: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError(f"configuration entry must be a table: {context}")
    unknown = set(value) - allowed
    if unknown:
        raise ValueError(f"unknown configuration key: {context}.{min(unknown)}")
    return value


def unique_strings(value: object, context: str, *, empty: bool = False) -> list[str]:
    if not isinstance(value, list) or (not value and not empty):
        raise ValueError(f"{context} must be a non-empty unique list")
    if any(not isinstance(item, str) or not item.strip() or item != item.strip() for item in value):
        raise ValueError(f"invalid string in {context}")
    if len(set(value)) != len(value):
        raise ValueError(f"duplicate value in {context}")
    return value


def resolve_search_configuration(raw: dict[str, dict[str, Any]]) -> dict[str, Any]:
    profile = checked_table(
        raw["profile.toml"], {"version", "direction_order", "directions", "aliases"}, "profile"
    )
    plans = checked_table(raw["run_plans.toml"], {"version", "presets"}, "run_plans")
    if type(profile.get("version")) is not int or profile["version"] != 2:
        raise ValueError("profile requires version 2")
    if type(plans.get("version")) is not int or plans["version"] != 2:
        raise ValueError("run_plans requires version 2")
    order = unique_strings(profile.get("direction_order"), "profile.direction_order")
    directions = checked_table(profile.get("directions"), set(order), "profile.directions")
    if len(order) > 3 or set(directions) != set(order):
        raise ValueError("profile must define one to three ordered directions")
    canonical: dict[str, str] = {}
    # This projection serves existing reports only. V2 execution keeps all
    # direction requirements and never selects terms from this flattened view.
    by_priority: dict[str, list[str]] = {priority: [] for priority in PRIORITY_ORDER}
    for priority in PRIORITY_ORDER:
        for direction in order:
            item = checked_table(
                directions[direction], {"label", *PRIORITIES}, f"direction.{direction}"
            )
            if not isinstance(item.get("label"), str) or not item["label"].strip():
                raise ValueError(f"missing direction label: {direction}")
            terms = unique_strings(
                item.get(priority), f"direction.{direction}.{priority}", empty=True
            )
            all_terms = [term for p in PRIORITY_ORDER for term in item.get(p, [])]
            if len(all_terms) != len(set(all_terms)):
                raise ValueError(f"duplicate direction search term: {direction}")
            for term in terms:
                if len(term) > 100:
                    raise ValueError("canonical search term exceeds 100 characters")
                # Exact queries are case-sensitive identities. Do not silently
                # treat differently cased expressions as the same platform query.
                previous = canonical.get(term.casefold())
                if previous is not None and previous != term:
                    raise ValueError(f"ambiguous canonical search term: {term}")
                if previous is None:
                    by_priority[priority].append(term)
                canonical[term.casefold()] = term
    if not canonical:
        raise ValueError("profile has no search terms")
    presets = checked_table(plans.get("presets"), {"daily", "weekly"}, "presets")
    for name, priorities, scope in [
        ("daily", ["p0", "p1"], "regular"),
        ("weekly", list(PRIORITY_ORDER), "full"),
    ]:
        preset = checked_table(
            presets.get(name), {"label", "priorities", "scope"}, f"presets.{name}"
        )
        if preset.get("priorities") != priorities or preset.get("scope") != scope:
            raise ValueError(f"invalid preset scope/priorities: {name}")
        if not isinstance(preset.get("label"), str) or not preset["label"].strip():
            raise ValueError(f"missing preset label: {name}")
    sources = [source for source, site in raw["sites.toml"]["sites"].items() if site["enabled"]]
    aliases = checked_table(profile.get("aliases", {}), set(sources), "profile.aliases")
    for source, values in aliases.items():
        if not isinstance(values, dict) or any(
            term not in canonical.values()
            or not isinstance(alias, str)
            or not alias.strip()
            or alias != alias.strip()
            or len(alias) > 100
            for term, alias in values.items()
        ):
            raise ValueError(f"invalid search alias: {source}")
    groups = [
        {
            "priority": priority,
            "terms": terms,
            "tier": TIERS[priority],
            "freshness_days": 1 if priority in {"p0", "p1"} else 7,
            "rotation": "daily_all_sites" if priority in {"p0", "p1"} else "weekly",
        }
        for priority, terms in by_priority.items()
        if terms
    ]
    return {
        "sources": sources,
        "groups": groups,
        "coverage": {
            source: {
                city: {"automated_priorities": ["p0", "p1"], "aliases": aliases.get(source, {})}
                for city in raw["sites.toml"]["sites"][source]["cities"]
            }
            for source in sources
        },
    }
