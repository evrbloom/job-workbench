from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from app.config_bundle import config_bundle
from app.sources.types import SITE_SOURCES, SiteSource


@dataclass(frozen=True)
class SiteConfig:
    source: SiteSource
    enabled: bool
    automation_enabled: bool
    batch_size: int
    search_cap: int
    total_field_path: tuple[str, ...]
    domains: tuple[str, ...]
    detail_path_pattern: str
    query_param: str
    search_method: str
    city_param: str
    pagination_params: frozenset[str]
    non_filter_params: frozenset[str]
    page_number_param: str
    page_index_base: int
    absolute_platform_rank: bool
    derive_rank_from_page: bool
    completion_mode: str
    native_page_size: int
    request_city_params: tuple[str, ...]
    city_evidence: str
    request_defaults: dict[str, Any]
    timezone: str
    sqlite_timezone_modifier: str
    detail_rate_policy: str
    detail_trigger_classification: str
    detail_queue_eligible_only: bool
    detail_queue_include_unrelated: bool
    detail_queue_skip_excluded: bool
    detail_queue_priorities: tuple[str, ...]
    detail_queue_cross_midnight: bool
    detail_hourly_cap: int
    detail_daily_stages: tuple[int, ...]
    detail_total_daily_cap: int
    detail_min_interval_seconds: int
    detail_failure_cooldown_hours: int
    jd_refresh_days: int
    search_plan_automated_priorities: frozenset[str]
    search_plan_automated_terms: dict[str, frozenset[str]]
    search_plan_priority_overrides: dict[str, dict[str, Any]]
    search_plan_track_overrides: dict[str, dict[str, Any]]
    search_plan_term_aliases: dict[str, str]
    # Adaptive hourly JD rate (liepin, 2026-10-20): no daily cap, user-set hourly maximum,
    # automatic ramp after clean active hours, halving or reset on risk events.
    jd_rate_start: int
    jd_rate_step: int
    jd_rate_floor: int
    jd_rate_clean_hours: int
    jd_rate_default_max: int
    cities: dict[str, str]
    observed_filters: dict[str, dict[str, str]]
    search_base_url: str
    search_static_params: dict[str, str]
    experience_param: str
    experience_url_filter: bool
    listing_mode: str
    daily_settlement_min_coverage: float
    absence_lifecycle_enabled: bool
    active_window_days: int
    stale_window_min_flow_days: int
    jd_strategy: str
    split_mode: str
    split_scope: str
    listing_interval_start_seconds: int
    listing_interval_min_seconds: int
    listing_interval_step_seconds: int
    listing_clean_minutes: int
    listing_clean_pages: int
    listing_risk_memory_hours: int
    listing_verification_backoff_multiplier: int
    listing_rate_limit_backoff_multiplier: int
    list_rerun_min_hours: int
    list_rerun_max_per_day: int
    term_switch_seconds: int
    max_navigations_per_10min: int
    action_min_interval_seconds: int
    action_max_per_minute: int
    action_max_per_hour: int
    listing_daily_batch_cap: int
    search_response_paths: tuple[str, ...]
    verification_codes: frozenset[int]
    login_expired_codes: frozenset[int]
    rate_limit_codes: frozenset[int]
    forced_logout_codes: frozenset[int]
    login_expired_window_minutes: int
    brake_on_verification: bool
    brake_requires_confirmation: bool
    known_benign_codes: dict[str, frozenset[int]]
    detail_queue_job_types: tuple[str, ...]
    detail_id_offset: int

    @property
    def blocking_codes(self) -> frozenset[int]:
        return (
            self.login_expired_codes
            | self.rate_limit_codes
            | self.forced_logout_codes
            | self.verification_codes
        )

    @property
    def brake_codes(self) -> frozenset[int]:
        return self.rate_limit_codes | self.forced_logout_codes | self.verification_codes


@lru_cache(maxsize=1)
def site_configs() -> dict[SiteSource, SiteConfig]:
    raw = config_bundle().resolved_sites
    configs: dict[SiteSource, SiteConfig] = {}
    for source in SITE_SOURCES:
        item = raw.get(source)
        if not isinstance(item, dict):
            raise TypeError(f"missing site configuration: {source}")
        legacy_keys = {
            "hourly_detail_cap",
            "adaptive_jd_rate",
            "blocking_codes",
            "session_invalid_codes",
            "brake_codes",
        }.intersection(item)
        if legacy_keys:
            names = ", ".join(sorted(legacy_keys))
            raise ValueError(
                f"legacy site configuration key(s) for {source}: {names}; use the canonical "
                "detail rate policy and mutually exclusive status-code categories"
            )
        detail_rate_policy = str(item.get("detail_rate_policy", "none"))
        if detail_rate_policy not in {"adaptive", "fixed_stages", "none"}:
            raise ValueError(f"invalid detail_rate_policy for {source}: {detail_rate_policy}")
        search_plan = item.get("search_plan", {})
        if not isinstance(search_plan, dict):
            raise TypeError(f"site search_plan must be a table: {source}")
        automated_priorities = search_plan.get(
            "automated_priorities", ["p0", "p1", "p2", "p3", "spare"]
        )
        if not isinstance(automated_priorities, list):
            raise TypeError(f"site search_plan automated_priorities must be a list: {source}")
        priority_overrides = search_plan.get("priority_overrides", {})
        if not isinstance(priority_overrides, dict):
            raise TypeError(f"site search_plan priority_overrides must be a table: {source}")
        if any(not isinstance(values, dict) for values in priority_overrides.values()):
            raise TypeError(f"site search_plan priority override must be a table: {source}")
        track_overrides = search_plan.get("track_overrides", {})
        if not isinstance(track_overrides, dict) or any(
            not isinstance(values, dict) for values in track_overrides.values()
        ):
            raise TypeError(f"site search_plan track_overrides must be a table: {source}")
        term_aliases = search_plan.get("aliases", {})
        if not isinstance(term_aliases, dict):
            raise TypeError(f"site search_plan aliases must be a table: {source}")
        known_benign_codes = item.get("known_benign_codes", {})
        if not isinstance(known_benign_codes, dict) or any(
            not isinstance(codes, list) for codes in known_benign_codes.values()
        ):
            raise TypeError(f"site known_benign_codes must map paths to code lists: {source}")
        code_categories = {
            "login_expired_codes": {int(value) for value in item.get("login_expired_codes", [])},
            "rate_limit_codes": {int(value) for value in item.get("rate_limit_codes", [])},
            "forced_logout_codes": {int(value) for value in item.get("forced_logout_codes", [])},
            "known_benign_codes": {
                int(code) for codes in known_benign_codes.values() for code in codes
            },
        }
        owners: dict[int, list[str]] = {}
        for category, codes in code_categories.items():
            for code in codes:
                owners.setdefault(code, []).append(category)
        overlaps = {code: names for code, names in owners.items() if len(names) > 1}
        if overlaps:
            raise ValueError(f"overlapping status code categories for {source}: {overlaps}")
        automated_terms = search_plan.get("automated_terms", {})
        if not isinstance(automated_terms, dict) or any(
            not isinstance(values, list) for values in automated_terms.values()
        ):
            raise TypeError(f"site search_plan automated_terms must be a table of lists: {source}")
        configs[source] = SiteConfig(
            source=source,
            enabled=bool(item.get("enabled", False)),
            automation_enabled=bool(item.get("automation_enabled", False)),
            batch_size=int(item.get("batch_size", 0)),
            search_cap=int(item.get("search_cap", 0)),
            total_field_path=tuple(str(item.get("total_field_path", "")).split(".")),
            domains=tuple(item.get("domains", [])),
            detail_path_pattern=str(item.get("detail_path_pattern", "")),
            query_param=str(item.get("query_param", "query")),
            search_method=str(item.get("search_method", "GET")),
            city_param=str(item.get("city_param", "city")),
            pagination_params=frozenset(item.get("pagination_params", ["page", "pageSize"])),
            non_filter_params=frozenset(item.get("non_filter_params", [])),
            page_number_param=str(item.get("page_number_param", "page")),
            page_index_base=int(item.get("page_index_base", 1)),
            absolute_platform_rank=bool(item.get("absolute_platform_rank", False)),
            derive_rank_from_page=bool(item.get("derive_rank_from_page", True)),
            completion_mode=str(item.get("completion_mode", "has_more")),
            native_page_size=int(item.get("native_page_size", 0)),
            request_city_params=tuple(
                item.get("request_city_params", [item.get("city_param", "city")])
            ),
            city_evidence=str(item.get("city_evidence", "request")),
            request_defaults=dict(item.get("request_defaults", {})),
            timezone=str(item.get("timezone", "Asia/Shanghai")),
            sqlite_timezone_modifier=str(item.get("sqlite_timezone_modifier", "+0 hours")),
            detail_rate_policy=detail_rate_policy,
            detail_trigger_classification=str(item.get("detail_trigger_classification", "none")),
            detail_queue_eligible_only=bool(item.get("detail_queue_eligible_only", False)),
            detail_queue_include_unrelated=bool(item.get("detail_queue_include_unrelated", False)),
            detail_queue_skip_excluded=bool(item.get("detail_queue_skip_excluded", True)),
            detail_queue_priorities=tuple(
                str(v) for v in item.get("detail_queue_priorities", ["p0"])
            ),
            detail_queue_cross_midnight=bool(item.get("detail_queue_cross_midnight", False)),
            detail_hourly_cap=int(item.get("detail_hourly_cap", 15)),
            detail_daily_stages=tuple(int(value) for value in item.get("detail_daily_stages", [])),
            detail_total_daily_cap=int(item.get("detail_total_daily_cap", 0)),
            detail_min_interval_seconds=int(item.get("detail_min_interval_seconds", 600)),
            detail_failure_cooldown_hours=int(item.get("detail_failure_cooldown_hours", 0)),
            jd_refresh_days=int(item.get("jd_refresh_days", 30)),
            search_plan_automated_priorities=frozenset(
                str(value) for value in automated_priorities
            ),
            search_plan_automated_terms={
                str(priority): frozenset(str(value) for value in values)
                for priority, values in automated_terms.items()
            },
            search_plan_priority_overrides={
                str(priority): dict(values) for priority, values in priority_overrides.items()
            },
            search_plan_track_overrides={
                str(track): dict(values) for track, values in track_overrides.items()
            },
            search_plan_term_aliases={
                str(term): str(alias) for term, alias in term_aliases.items()
            },
            jd_rate_start=int(item.get("jd_rate_start", 20)),
            jd_rate_step=int(item.get("jd_rate_step", 10)),
            jd_rate_floor=int(item.get("jd_rate_floor", 10)),
            jd_rate_clean_hours=int(item.get("jd_rate_clean_hours", 2)),
            jd_rate_default_max=int(item.get("jd_rate_default_max", 60)),
            cities={str(k): str(v) for k, v in item.get("cities", {}).items()},
            observed_filters={
                str(name): {str(label): str(code) for label, code in values.items()}
                for name, values in item.get("observed_filters", {}).items()
            },
            search_base_url=str(item.get("search_base_url", "")),
            search_static_params={
                str(key): str(value) for key, value in item.get("search_static_params", {}).items()
            },
            experience_param=str(item.get("experience_param", "")),
            experience_url_filter=bool(item.get("experience_url_filter", False)),
            listing_mode=str(item.get("listing_mode", "next_page")),
            daily_settlement_min_coverage=float(item.get("daily_settlement_min_coverage", 0.9)),
            absence_lifecycle_enabled=bool(item.get("absence_lifecycle_enabled", True)),
            active_window_days=int(item.get("active_window_days", 0)),
            stale_window_min_flow_days=int(item.get("stale_window_min_flow_days", 0)),
            jd_strategy=str(item.get("jd_strategy", "disabled")),
            split_mode=str(item.get("split_mode", "manual")),
            split_scope=str(item.get("split_scope", "all")),
            listing_interval_start_seconds=int(item.get("listing_interval_start_seconds", 15)),
            listing_interval_min_seconds=int(item.get("listing_interval_min_seconds", 10)),
            listing_interval_step_seconds=int(item.get("listing_interval_step_seconds", 1)),
            listing_clean_minutes=int(item.get("listing_clean_minutes", 15)),
            listing_clean_pages=int(item.get("listing_clean_pages", 10)),
            listing_risk_memory_hours=int(item.get("listing_risk_memory_hours", 72)),
            listing_verification_backoff_multiplier=int(
                item.get("listing_verification_backoff_multiplier", 2)
            ),
            listing_rate_limit_backoff_multiplier=int(
                item.get("listing_rate_limit_backoff_multiplier", 3)
            ),
            list_rerun_min_hours=int(item.get("list_rerun_min_hours", 0)),
            list_rerun_max_per_day=int(item.get("list_rerun_max_per_day", 0)),
            term_switch_seconds=int(item.get("term_switch_seconds", 60)),
            max_navigations_per_10min=int(item.get("max_navigations_per_10min", 20)),
            action_min_interval_seconds=int(item.get("action_min_interval_seconds", 6)),
            action_max_per_minute=int(item.get("action_max_per_minute", 10)),
            action_max_per_hour=int(item.get("action_max_per_hour", 360)),
            listing_daily_batch_cap=item["listing_daily_batch_cap"],
            search_response_paths=tuple(item.get("search_response_paths", [])),
            verification_codes=frozenset(item.get("verification_codes", [])),
            login_expired_codes=frozenset(
                int(value) for value in item.get("login_expired_codes", [])
            ),
            rate_limit_codes=frozenset(int(value) for value in item.get("rate_limit_codes", [])),
            forced_logout_codes=frozenset(
                int(value) for value in item.get("forced_logout_codes", [])
            ),
            login_expired_window_minutes=int(item.get("login_expired_window_minutes", 10)),
            brake_on_verification=bool(item.get("brake_on_verification", False)),
            brake_requires_confirmation=bool(item.get("brake_requires_confirmation", False)),
            known_benign_codes={
                str(path): frozenset(int(code) for code in codes)
                for path, codes in known_benign_codes.items()
            },
            detail_queue_job_types=tuple(
                str(value) for value in item.get("detail_queue_job_types", [])
            ),
            detail_id_offset=int(item.get("detail_id_offset", 0)),
        )
    return configs


def platform_items(source: str, pages: int, saved_items: int) -> int:
    """Native pagination positions; recommendation cards do not advance the page."""
    size = site_config(source).native_page_size
    return pages * size if size else saved_items


def site_config(source: SiteSource | str) -> SiteConfig:
    try:
        return site_configs()[source]  # type: ignore[index]
    except KeyError as error:
        raise ValueError(f"unknown site source: {source}") from error
