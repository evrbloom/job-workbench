"""V2 executable value validation and ordered field overrides (no DB or cache)."""

from __future__ import annotations

from typing import Any

from app.search_configuration import PRIORITIES, checked_table

VALUE_KEYS = {"core_depth", "max_items", "take_ratio"}


def checked_values(raw: object, context: str, cap: int) -> dict[str, Any]:
    values = checked_table(raw, VALUE_KEYS, context)
    for key in ("core_depth", "max_items"):
        value = values.get(key)
        if value is None and key == "core_depth":
            continue
        if key in values:
            if type(value) is not int or value < (1 if key == "max_items" else 0):
                raise ValueError(f"invalid unit {key}: {context}")
            if cap > 0 and value > cap:
                raise ValueError(f"search depth {key} exceeds platform_max: {context}")
    if "take_ratio" in values and (
        type(values["take_ratio"]) not in (float, int) or not 0 < values["take_ratio"] <= 1
    ):
        raise ValueError(f"invalid unit take_ratio: {context}")
    return values


def validate_unit_configuration(
    raw: dict[str, Any],
    *,
    caps: dict[str, int],
    terms: set[str],
    directions: set[str],
    cities: dict[str, set[str]],
) -> None:
    checked_table(raw, {"version", "regular", "sources"}, "unit_values")
    if type(raw.get("version")) is not int or raw["version"] != 2:
        raise ValueError("unit_values requires version 2")
    regular = checked_table(raw.get("regular", {}), {"priorities"}, "regular")
    for priority, values in checked_table(
        regular.get("priorities", {}), PRIORITIES, "regular.priorities"
    ).items():
        checked_values(values, f"regular.priorities.{priority}", 0)
    sources = checked_table(raw.get("sources"), set(caps), "unit_values.sources")
    if set(sources) != set(caps):
        raise ValueError("unit values must define every enabled source")

    def term_values(raw_terms: object, context: str, cap: int) -> None:
        for term, value in checked_table(raw_terms, terms, context).items():
            checked_values(value, f"{context}.{term}", cap)

    def direction_values(raw_dirs: object, context: str, cap: int) -> None:
        for direction, value in checked_table(raw_dirs, directions, context).items():
            checked_table(value, {"terms"}, f"{context}.{direction}")
            term_values(value.get("terms", {}), f"{context}.{direction}.terms", cap)

    for source, value in sources.items():
        context = f"sources.{source}"
        cap = caps[source]
        checked_table(
            value,
            {"defaults", "terms", "cities", "directions", "daily_review", "min_depth", "step"},
            context,
        )
        checked_values(value.get("defaults", {}), f"{context}.defaults", cap)
        term_values(value.get("terms", {}), f"{context}.terms", cap)
        direction_values(value.get("directions", {}), f"{context}.directions", cap)
        if type(value.get("daily_review", False)) is not bool:
            raise ValueError(f"invalid review flag: {context}")
        for key, default, minimum in [("min_depth", 0, 0), ("step", 1, 1)]:
            number = value.get(key, default)
            if type(number) is not int or number < minimum:
                raise ValueError(f"invalid review {key}: {context}")
        for city, city_value in checked_table(
            value.get("cities", {}), cities[source], f"{context}.cities"
        ).items():
            checked_table(city_value, {"defaults", "terms", "directions"}, f"{context}.{city}")
            checked_values(city_value.get("defaults", {}), f"{context}.{city}.defaults", cap)
            term_values(city_value.get("terms", {}), f"{context}.{city}.terms", cap)
            direction_values(city_value.get("directions", {}), f"{context}.{city}.directions", cap)


def unit_parameters(
    raw: dict[str, Any],
    source: str,
    city_key: str,
    direction: str,
    canonical_term: str,
    priority: str,
) -> dict[str, Any]:
    site = raw["sources"][source]
    city = site.get("cities", {}).get(city_key, {})
    layers = [
        site.get("defaults", {}),
        raw.get("regular", {}).get("priorities", {}).get(priority, {}),
        site.get("terms", {}).get(canonical_term, {}),
        city.get("defaults", {}),
        city.get("terms", {}).get(canonical_term, {}),
        site.get("directions", {}).get(direction, {}).get("terms", {}).get(canonical_term, {}),
        city.get("directions", {}).get(direction, {}).get("terms", {}).get(canonical_term, {}),
    ]
    result: dict[str, Any] = {}
    for layer in layers:
        result.update(layer)
    return result
