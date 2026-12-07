from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from app.config_bundle import config_bundle
from app.search_configuration import resolve_search_configuration
from app.services.unit_values import resolve_unit_values
from app.sources.config import site_config

PRIORITIES = {"p0", "p1", "p2", "p3", "spare"}


@dataclass(frozen=True)
class SearchPlanEntry:
    source: str
    term: str
    tier: str
    freshness_days: int
    priority: str = "p2"
    max_items: int | None = None
    rotation: str = "weekly"
    # False keeps the term for classification/lifecycle vocabulary only; it never
    # enters an automated Flow (e.g. BOSS P1+ under D-062).
    automated: bool = True
    canonical_term: str | None = None
    track: str = "main"
    probe: bool = False
    take_ratio: float = 1.0

    city_key: str = "xian"

    @property
    def key(self) -> tuple[str, str]:
        return self.source, self.identity_term.casefold()

    @property
    def actual_key(self) -> tuple[str, str]:
        return self.source, self.term.strip().casefold()

    @property
    def dimension_key(self) -> tuple[str, str, str]:
        return self.source, self.city_key, self.identity_term.casefold()

    @property
    def actual_dimension_key(self) -> tuple[str, str, str]:
        return self.source, self.city_key, self.term.strip().casefold()

    @property
    def identity_term(self) -> str:
        return (self.canonical_term or self.term).strip()


def default_search_plan_path() -> Path:
    return Path(__file__).resolve().parents[2] / "config" / "profile.toml"


def effective_max_items(
    entry: SearchPlanEntry, *, search_cap: int, platform_total: int | None = None
) -> int | None:
    return resolve_unit_values(
        entry.source,
        entry.identity_term,
        city_key=entry.city_key,
        priority=entry.priority,
        platform_total=platform_total,
        max_items=entry.max_items,
        take_ratio=entry.take_ratio,
        search_cap=search_cap,
    ).max_items


def search_plan_lookup(
    plan: tuple[SearchPlanEntry, ...] | None = None,
) -> dict[tuple[str, str], SearchPlanEntry]:
    result: dict[tuple[str, str], SearchPlanEntry] = {}
    for entry in plan or load_search_plan():
        for key in {entry.key, entry.actual_key}:
            result.setdefault(key, entry)
    return result


def load_search_plan(
    path: Path | None = None, *, cities: tuple[str, ...] | None = None
) -> tuple[SearchPlanEntry, ...]:
    """Legacy report/executor projection; V2 selection uses compile_selection.

    Reports without a city selector retain the configured primary-city scope.
    Shared words appear once at their highest priority in this read-only view;
    execution snapshots retain the separate direction requirements instead.
    """
    bundle = config_bundle()
    raw = (
        bundle.raw
        if path is None
        else {
            **bundle.raw,
            "profile.toml": tomllib.loads(path.read_text(encoding="utf-8")),
        }
    )
    config = resolve_search_configuration(raw)
    entries = []
    for group in config["groups"]:
        for term in group["terms"]:
            for source in config["sources"]:
                policy = site_config(source)
                for city in cities or (bundle.site_scope(source).primary_city,):
                    if city not in bundle.site_scope(source).cities:
                        raise ValueError(f"unknown enabled city: {source}/{city}")
                    unit = resolve_unit_values(
                        source, term, city_key=city, priority=group["priority"]
                    )
                    actual = policy.search_plan_term_aliases.get(term, term)
                    entries.append(
                        SearchPlanEntry(
                            source,
                            actual,
                            group["tier"],
                            group["freshness_days"],
                            group["priority"],
                            unit.plan_max_items,
                            group["rotation"],
                            group["priority"] in {"p0", "p1"},
                            term if actual != term else None,
                            take_ratio=unit.take_ratio,
                            city_key=city,
                        )
                    )
    return tuple(entries)
