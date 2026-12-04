from __future__ import annotations

import hashlib
import json
import re
import stat
import sys
import tomllib
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.search_configuration import resolve_search_configuration
from app.sources.types import REQUIRED_LISTING_BUDGET_SOURCES

CONFIG_FILES = (
    "sites.toml",
    "protocols.toml",
    "policy_templates.toml",
    "profile.toml",
    "unit_values.toml",
    "run_plans.toml",
    "match_rules.toml",
    "guardrails.toml",
)
POLICY_KINDS = {"flow", "pace", "jd", "scope", "lifecycle", "risk"}
MERGED_POLICY_KINDS = ("flow", "pace", "jd", "lifecycle", "risk")
SITE_KEYS = {"enabled", "protocol", "policies", "cities"}
PROTOCOL_KEYS = {
    "batch_size",
    "search_cap",
    "total_field_path",
    "domains",
    "detail_path_pattern",
    "query_param",
    "search_method",
    "city_param",
    "pagination_params",
    "non_filter_params",
    "page_number_param",
    "page_index_base",
    "absolute_platform_rank",
    "derive_rank_from_page",
    "completion_mode",
    "timezone",
    "sqlite_timezone_modifier",
    "detail_trigger_classification",
    "search_base_url",
    "search_static_params",
    "experience_param",
    "experience_url_filter",
    "detail_queue_job_types",
    "detail_id_offset",
    "login_expired_codes",
    "rate_limit_codes",
    "forced_logout_codes",
    "known_benign_codes",
    "city_codes",
    "observed_filters",
    "native_page_size",
    "request_city_params",
    "city_evidence",
    "request_defaults",
    "verification_codes",
    "search_response_paths",
}
SCOPE_KEYS = {
    "primary_city",
    "remote_key",
    "remote_label",
    "remote_terms",
    "automation_remote_terms",
    "excluded_employment_flags",
    "cities",
}
TEMPLATE_KEYS = {
    "flow": {"automation_enabled", "listing_mode", "jd_strategy", "split_mode", "split_scope"},
    "pace": {
        "listing_interval_start_seconds",
        "listing_interval_min_seconds",
        "listing_interval_step_seconds",
        "listing_clean_minutes",
        "listing_clean_pages",
        "listing_risk_memory_hours",
        "listing_verification_backoff_multiplier",
        "listing_rate_limit_backoff_multiplier",
        "list_rerun_min_hours",
        "list_rerun_max_per_day",
        "term_switch_seconds",
        "max_navigations_per_10min",
        "action_min_interval_seconds",
        "action_max_per_minute",
        "action_max_per_hour",
        "listing_daily_batch_cap",
    },
    "jd": {
        "detail_rate_policy",
        "detail_queue_eligible_only",
        "detail_queue_include_unrelated",
        "detail_queue_skip_excluded",
        "detail_queue_priorities",
        "detail_queue_cross_midnight",
        "detail_hourly_cap",
        "detail_daily_stages",
        "detail_total_daily_cap",
        "detail_min_interval_seconds",
        "detail_failure_cooldown_hours",
        "jd_refresh_days",
        "jd_rate_start",
        "jd_rate_step",
        "jd_rate_floor",
        "jd_rate_clean_hours",
        "jd_rate_default_max",
    },
    "scope": SCOPE_KEYS,
    "lifecycle": {
        "daily_settlement_min_coverage",
        "absence_lifecycle_enabled",
        "active_window_days",
        "stale_window_min_flow_days",
    },
    "risk": {
        "login_expired_window_minutes",
        "brake_on_verification",
        "brake_requires_confirmation",
    },
}
JD_COMMON_KEYS = {key for key in TEMPLATE_KEYS["jd"] if key.startswith("detail_queue_")} | {
    "detail_rate_policy",
    "jd_refresh_days",
}
JD_POLICY_KEYS = {
    "none": JD_COMMON_KEYS,
    "fixed_stages": JD_COMMON_KEYS
    | {
        "detail_hourly_cap",
        "detail_daily_stages",
        "detail_total_daily_cap",
        "detail_min_interval_seconds",
        "detail_failure_cooldown_hours",
    },
    "adaptive": JD_COMMON_KEYS | {key for key in TEMPLATE_KEYS["jd"] if key.startswith("jd_rate_")},
}
DECISION_PATTERN = re.compile(r"^D-[0-9]{3}$")
README_REF_PATTERN = re.compile(r"config-ref:\s*([a-z_]+\.toml)#([a-zA-Z0-9_.]+)")

# SHA-256 of the sorted (path, direction, aggregate, baseline) D-093 adoption set.
# The values themselves live only in guardrails.toml; this fingerprint makes the
# original baseline immutable while allowing append-only relaxations.
APPROVED_BASELINE_DIGEST = "6bef7f4ec7642b0c8785c06a38e8e3c358756a40110661affce802175dd57a2b"


@dataclass(frozen=True)
class CityScope:
    key: str
    label: str
    aliases: tuple[str, ...]
    code: str


@dataclass(frozen=True)
class SiteScope:
    source: str
    primary_city: str
    cities: dict[str, CityScope]
    remote_key: str
    remote_label: str
    remote_terms: tuple[str, ...]
    automation_remote_terms: tuple[str, ...]
    excluded_employment_flags: frozenset[str]


@dataclass(frozen=True)
class ConfigBundle:
    config_dir: Path
    raw: dict[str, dict[str, Any]]
    resolved_sites: dict[str, dict[str, Any]]
    scopes: dict[str, SiteScope]
    company_rules: dict[str, Any]

    def site_scope(self, source: str) -> SiteScope:
        try:
            return self.scopes[source]
        except KeyError as error:
            raise ValueError(f"unknown site scope: {source}") from error

    def shared_match_scope(self) -> SiteScope:
        enabled = [
            self.scopes[source]
            for source, values in self.resolved_sites.items()
            if values["enabled"]
        ]
        if not enabled:
            raise ValueError("match scope requires at least one enabled site")

        def signature(scope: SiteScope) -> tuple[object, ...]:
            return (
                scope.primary_city,
                scope.remote_key,
                scope.remote_label,
                scope.remote_terms,
                scope.automation_remote_terms,
                scope.excluded_employment_flags,
            )

        if any(signature(scope) != signature(enabled[0]) for scope in enabled[1:]):
            raise ValueError("enabled sites must share one match location/employment scope")
        cities: dict[str, CityScope] = {}
        for scope in enabled:
            for key, city in scope.cities.items():
                previous = cities.get(key)
                if previous and (previous.label, previous.aliases) != (city.label, city.aliases):
                    raise ValueError(f"conflicting match city definition: {key}")
                cities.setdefault(key, city)
        return replace(enabled[0], cities=cities)


def default_config_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "config"


def _read_bundle(config_dir: Path) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for filename in CONFIG_FILES:
        path = config_dir / filename
        if not path.is_file():
            raise ValueError(f"missing configuration file: {filename}")
        with path.open("rb") as handle:
            result[filename] = tomllib.load(handle)
    return result


def _table(value: object, context: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError(f"configuration entry must be a table: {context}")
    return value


def _keys(value: dict[str, Any], allowed: set[str], context: str) -> None:
    unknown = set(value) - allowed
    if unknown:
        raise ValueError(f"unknown configuration key: {context}.{min(unknown)}")


def _config_value(root: dict[str, Any], path: str) -> object:
    value: object = root
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            raise ValueError(f"guardrail path does not exist: {path}")
        value = value[part]
    return value


def _validate_readme(config_dir: Path, raw: dict[str, dict[str, Any]]) -> None:
    readme = config_dir / "README.md"
    if not readme.is_file():
        raise ValueError("missing configuration documentation: backend/config/README.md")
    references = README_REF_PATTERN.findall(readme.read_text(encoding="utf-8"))
    if not references:
        raise ValueError("configuration README must contain checked config-ref markers")
    for filename, path in references:
        if filename not in raw:
            raise ValueError(f"README references unknown configuration file: {filename}")
        _config_value(raw[filename], path)


def _baseline_digest(entries: list[dict[str, Any]]) -> str:
    frozen = [
        {
            "path": item.get("path"),
            "direction": item.get("direction"),
            "aggregate": item.get("aggregate"),
            "baseline": item.get("baseline"),
        }
        for item in entries
    ]
    payload = json.dumps(frozen, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def _validate_guardrails(
    raw: dict[str, dict[str, Any]], *, decisions_text: str, check_baseline: bool
) -> None:
    guard_file = raw["guardrails.toml"]
    _keys(guard_file, {"version", "guardrails"}, "guardrails.toml")
    entries = guard_file.get("guardrails")
    if guard_file.get("version") != 1 or not isinstance(entries, list) or not entries:
        raise ValueError("guardrails.toml must contain version 1 and guardrail entries")
    if check_baseline and _baseline_digest(entries) != APPROVED_BASELINE_DIGEST:
        raise ValueError("D-093 guardrail baseline is immutable; append a relaxation instead")

    root = {"templates": raw["policy_templates.toml"].get("templates", {})}
    seen: set[str] = set()
    for item in entries:
        if not isinstance(item, dict):
            raise TypeError("guardrail entry must be a table")
        _keys(
            item,
            {"path", "direction", "baseline", "aggregate", "relaxations"},
            "guardrails",
        )
        path = str(item.get("path", ""))
        if not path or path in seen:
            raise ValueError(f"duplicate or empty guardrail path: {path}")
        seen.add(path)
        direction = item.get("direction")
        if direction not in {"min", "max"}:
            raise ValueError(f"invalid guardrail direction: {path}")
        baseline = item.get("baseline")
        if isinstance(baseline, bool) or not isinstance(baseline, (int, float)):
            raise TypeError(f"guardrail baseline must be numeric: {path}")
        effective = float(baseline)
        relaxations = item.get("relaxations", [])
        if not isinstance(relaxations, list):
            raise TypeError(f"guardrail relaxations must be a list: {path}")
        decisions: set[str] = set()
        for relaxation in relaxations:
            if not isinstance(relaxation, dict) or set(relaxation) != {"approved", "decision"}:
                raise ValueError(f"invalid guardrail relaxation: {path}")
            approved = relaxation["approved"]
            decision = str(relaxation["decision"])
            if isinstance(approved, bool) or not isinstance(approved, (int, float)):
                raise TypeError(f"guardrail relaxation must be numeric: {path}")
            if not DECISION_PATTERN.fullmatch(decision) or decision in decisions:
                raise ValueError(f"invalid guardrail decision: {path}/{decision}")
            if not re.search(
                rf"^\s*-?\s*\*\*{re.escape(decision)}\b", decisions_text, re.MULTILINE
            ):
                raise ValueError(f"guardrail decision is not recorded: {decision}")
            next_value = float(approved)
            if (direction == "min" and next_value >= effective) or (
                direction == "max" and next_value <= effective
            ):
                raise ValueError(f"guardrail relaxations must be monotonically aggressive: {path}")
            decisions.add(decision)
            effective = next_value

        configured = _config_value(root, path)
        aggregate = item.get("aggregate")
        if aggregate is not None:
            if aggregate != "max" or not isinstance(configured, list) or not configured:
                raise ValueError(f"unsupported guardrail aggregate: {path}")
            configured = max(configured)
        if isinstance(configured, bool) or not isinstance(configured, (int, float)):
            raise TypeError(f"guardrail target must be numeric: {path}")
        if direction == "min" and float(configured) < effective:
            raise ValueError(f"configuration is below the approved safety minimum: {path}")
        if direction == "max" and float(configured) > effective:
            raise ValueError(f"configuration exceeds the approved safety maximum: {path}")


def load_config_bundle(
    config_dir: Path | None = None,
    *,
    decisions_path: Path | None = None,
    check_baseline: bool = True,
) -> ConfigBundle:
    root = config_dir or default_config_dir()
    raw = _read_bundle(root)
    _validate_readme(root, raw)
    sites_file = raw["sites.toml"]
    protocols_file = raw["protocols.toml"]
    templates_file = raw["policy_templates.toml"]
    _keys(sites_file, {"sites"}, "sites.toml")
    _keys(protocols_file, {"protocols"}, "protocols.toml")
    _keys(templates_file, {"templates"}, "policy_templates.toml")
    sites = _table(sites_file.get("sites"), "sites")
    protocols = _table(protocols_file.get("protocols"), "protocols")
    templates = _table(templates_file.get("templates"), "templates")
    if set(templates) != POLICY_KINDS:
        raise ValueError("policy_templates.toml must define flow/pace/jd/scope/lifecycle/risk")

    template_cache: dict[tuple[str, str], dict[str, Any]] = {}

    def resolved_template(
        kind: str, name: str, stack: tuple[tuple[str, str], ...] = ()
    ) -> dict[str, Any]:
        key = (kind, name)
        if key in template_cache:
            return template_cache[key]
        if key in stack:
            chain = " -> ".join(
                f"{item_kind}.{item_name}" for item_kind, item_name in (*stack, key)
            )
            raise ValueError(f"circular policy template reference: {chain}")
        category = _table(templates[kind], f"templates.{kind}")
        if name not in category:
            raise ValueError(f"missing policy template: {kind}/{name}")
        item = dict(_table(category[name], f"templates.{kind}.{name}"))
        _keys(item, TEMPLATE_KEYS[kind] | {"extends"}, f"templates.{kind}.{name}")
        parent = item.pop("extends", None)
        result = (
            {**resolved_template(kind, str(parent), (*stack, key)), **item}
            if parent is not None
            else item
        )
        if kind == "jd":
            policy = result.get("detail_rate_policy")
            if policy not in JD_POLICY_KEYS:
                raise ValueError(f"invalid detail_rate_policy: {name}/{policy}")
            _keys(result, JD_POLICY_KEYS[policy], f"templates.jd.{name}/{policy}")
        template_cache[key] = result
        return result

    decisions = decisions_path or root.parents[1] / "docs" / "decisions.md"
    decisions_text = decisions.read_text(encoding="utf-8")
    resolved_templates = {
        kind: {name: resolved_template(kind, name) for name in category}
        for kind, category in templates.items()
    }
    guardrail_raw = {**raw, "policy_templates.toml": {"templates": resolved_templates}}
    _validate_guardrails(
        guardrail_raw, decisions_text=decisions_text, check_baseline=check_baseline
    )
    plan_raw = resolve_search_configuration(raw)

    coverage = _table(plan_raw.get("coverage", {}), "search_plan.coverage")
    resolved: dict[str, dict[str, Any]] = {}
    scopes: dict[str, SiteScope] = {}
    for source, site_value in sites.items():
        site = _table(site_value, f"sites.{source}")
        _keys(site, SITE_KEYS, f"sites.{source}")
        protocol_name = str(site.get("protocol", ""))
        if protocol_name not in protocols:
            raise ValueError(f"missing protocol reference: {source}/{protocol_name}")
        protocol = dict(_table(protocols[protocol_name], f"protocols.{protocol_name}"))
        _keys(protocol, PROTOCOL_KEYS, f"protocols.{protocol_name}")
        native_size = protocol.get("native_page_size", 0)
        if type(native_size) is not int or native_size < 0:
            raise ValueError(f"invalid native_page_size: {protocol_name}")
        if protocol.get("city_evidence", "request") not in {"request", "bound_page_url"}:
            raise ValueError(f"invalid city_evidence: {protocol_name}")
        _table(protocol.get("request_defaults", {}), f"protocols.{protocol_name}.request_defaults")
        code_owners: dict[int, list[str]] = {}
        for category in (
            "login_expired_codes",
            "rate_limit_codes",
            "forced_logout_codes",
            "verification_codes",
        ):
            codes = protocol.get(category, [])
            if (
                not isinstance(codes, list)
                or any(type(code) is not int for code in codes)
                or len(codes) != len(set(codes))
            ):
                raise ValueError(f"invalid status codes: {source}/{category}")
            for code in codes:
                code_owners.setdefault(int(code), []).append(category)
        for path, codes in _table(
            protocol.get("known_benign_codes", {}),
            f"protocols.{protocol_name}.known_benign_codes",
        ).items():
            for code in codes:
                code_owners.setdefault(int(code), []).append(f"known_benign_codes[{path}]")
        overlaps = {code: owners for code, owners in code_owners.items() if len(owners) > 1}
        if overlaps:
            raise ValueError(f"overlapping status code categories for {source}: {overlaps}")
        paths = protocol.get("search_response_paths", [])
        if (
            not isinstance(paths, list)
            or any(
                not isinstance(path, str) or not path.startswith("/") or "?" in path or "#" in path
                for path in paths
            )
            or len(paths) != len(set(paths))
        ):
            raise ValueError(f"invalid search_response_paths: {source}")
        refs = _table(site.get("policies"), f"sites.{source}.policies")
        if set(refs) != POLICY_KINDS:
            raise ValueError(f"site must reference every policy kind: {source}")
        for kind, name in refs.items():
            resolved_template(kind, str(name))

        scope_raw = resolved_template("scope", str(refs["scope"]))
        _keys(scope_raw, SCOPE_KEYS, f"scope.{refs['scope']}")
        scope_cities = _table(scope_raw.get("cities"), f"scope.{refs['scope']}.cities")
        protocol_codes = _table(protocol.pop("city_codes"), f"protocols.{protocol_name}.city_codes")
        city_values = _table(site.get("cities", {}), f"sites.{source}.cities")
        city_scopes: dict[str, CityScope] = {}
        legacy_cities: dict[str, str] = {}
        for city_key, city_value in city_values.items():
            city = _table(city_value, f"sites.{source}.cities.{city_key}")
            _keys(city, set(), f"sites.{source}.cities.{city_key}")
            if city_key not in scope_cities:
                raise ValueError(f"city missing from scope template: {source}/{city_key}")
            if city_key not in protocol_codes:
                raise ValueError(f"city missing protocol code: {source}/{city_key}")
            definition = _table(scope_cities[city_key], f"scope.city.{city_key}")
            _keys(definition, {"label", "aliases"}, f"scope.city.{city_key}")
            label = str(definition.get("label", "")).strip()
            aliases = tuple(str(value) for value in definition.get("aliases", []))
            code = str(protocol_codes[city_key])
            if not label or not code:
                raise ValueError(f"city label/code cannot be empty: {source}/{city_key}")
            city_scopes[city_key] = CityScope(city_key, label, aliases, code)
            legacy_cities[label] = code
        primary_city = str(scope_raw.get("primary_city", ""))
        if site.get("enabled") and primary_city not in city_scopes:
            raise ValueError(f"enabled site is missing its primary city: {source}/{primary_city}")
        scopes[source] = SiteScope(
            source=str(source),
            primary_city=primary_city,
            cities=city_scopes,
            remote_key=str(scope_raw.get("remote_key", "remote")),
            remote_label=str(scope_raw.get("remote_label", "远程")),
            remote_terms=tuple(str(value) for value in scope_raw.get("remote_terms", [])),
            automation_remote_terms=tuple(
                str(value) for value in scope_raw.get("automation_remote_terms", [])
            ),
            excluded_employment_flags=frozenset(
                str(value) for value in scope_raw.get("excluded_employment_flags", [])
            ),
        )

        item = {"enabled": site.get("enabled"), **protocol, "cities": legacy_cities}
        for kind in MERGED_POLICY_KINDS:
            values = resolved_template(kind, str(refs[kind]))
            overlap = set(item).intersection(values)
            if overlap:
                raise ValueError(f"duplicate resolved configuration key: {source}/{min(overlap)}")
            item.update(values)
        cap = item.get(
            "listing_daily_batch_cap", 0 if source not in REQUIRED_LISTING_BUDGET_SOURCES else None
        )
        if (
            type(cap) is not int
            or cap < 0
            or (source in REQUIRED_LISTING_BUDGET_SOURCES and not 1 <= cap <= 600)
        ):
            raise ValueError(f"invalid listing_daily_batch_cap: {source}")
        if cap and not item.get("search_response_paths"):
            raise ValueError(f"listing budget requires search_response_paths: {source}")
        item["listing_daily_batch_cap"] = cap
        source_coverage = _table(coverage.get(source, {}), f"coverage.{source}")
        search_policy = source_coverage.get(primary_city, {}) if primary_city else {}
        if not isinstance(search_policy, dict):
            raise TypeError(f"search coverage must be a table: {source}/{primary_city}")
        item["search_plan"] = search_policy
        resolved[str(source)] = item

    plan_sources = plan_raw["sources"]
    for source in plan_sources:
        if source not in scopes:
            raise ValueError(f"search plan references unknown site: {source}")
        if set(coverage[source]) != set(scopes[source].cities):
            raise ValueError(f"search plan coverage cities do not match site scope: {source}")
    from app.services.unit_configuration import validate_unit_configuration

    validate_unit_configuration(
        raw["unit_values.toml"],
        caps={source: resolved[source]["search_cap"] for source in plan_sources},
        terms={term for group in plan_raw["groups"] for term in group["terms"]},
        directions=set(raw["profile.toml"]["direction_order"]),
        cities={source: set(scopes[source].cities) for source in plan_sources},
    )

    match_rules = raw["match_rules.toml"]
    if "location" in match_rules or "company_flags" in _table(
        match_rules.get("hard_exclude", {}), "match_rules.hard_exclude"
    ):
        raise ValueError("match_rules location/employment scope must come from policy_templates")

    with (root / "rules.toml").open("rb") as handle:
        company_rules = tomllib.load(handle)
    bundle = ConfigBundle(root, raw, resolved, scopes, company_rules)
    bundle.shared_match_scope()
    return bundle


_offline_flow_bundle: ConfigBundle | None = None
_bundle_ever_served = False


def approved_flow_raw(raw: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The five reviewed runtime differences; no policy or algorithm overrides."""
    expected = deepcopy(raw)
    expected["policy_templates.toml"]["templates"]["flow"]["boss"]["automation_enabled"] = True
    expected["sites.toml"]["sites"]["liepin"]["enabled"] = False
    del expected["unit_values.toml"]["sources"]["liepin"]
    expected["profile.toml"]["directions"]["software"]["p1"] = []
    expected["protocols.toml"]["protocols"]["boss"]["search_base_url"] = (
        "https://flow.example.invalid/search"
    )
    return expected


def bind_offline_flow_bundle() -> ConfigBundle:
    """Publish one fully validated bundle from the active run's fixed child only."""
    global _offline_flow_bundle
    from app.offline_safety import require_database_path

    run_dir = require_database_path().parent
    bootstrap_modules = {
        "app",
        "app.offline_safety",
        "app.config_bundle",
        "app.search_configuration",
        "app.sources",
        "app.sources.types",
        "app.services",
        "app.services.unit_configuration",
    }
    consumers_loaded = any(
        (name == "app" or name.startswith("app.")) and name not in bootstrap_modules
        for name in sys.modules
    )
    if _offline_flow_bundle is not None or _bundle_ever_served or consumers_loaded:
        raise RuntimeError("Flow bundle must bind once before any configuration consumer")
    root = run_dir / "flow-config"
    if root.is_symlink() or not root.is_dir():
        raise PermissionError("Flow configuration requires the fixed regular run directory")
    for parent in root.parents:
        if parent.is_symlink():
            raise PermissionError("Symlink configuration ancestors are forbidden")
        if parent == run_dir:
            break
    expected_files = {*CONFIG_FILES, "rules.toml", "README.md"}
    if {path.name for path in root.iterdir()} != expected_files:
        raise ValueError("Flow configuration requires exactly the reviewed files")
    for name in expected_files:
        path = root / name
        if path.is_symlink() or not stat.S_ISREG(path.stat().st_mode):
            raise PermissionError("Flow configuration members must be regular files")
    project = Path(__file__).resolve().parents[2]
    candidate = load_config_bundle(
        root, decisions_path=project / "docs/decisions.md", check_baseline=True
    )
    default = load_config_bundle()
    if (
        candidate.raw != approved_flow_raw(default.raw)
        or candidate.company_rules != default.company_rules
    ):
        raise ValueError("Flow configuration differs from the approved five-change whitelist")
    for name in ("guardrails.toml", "run_plans.toml", "match_rules.toml", "rules.toml"):
        if (root / name).read_bytes() != (default.config_dir / name).read_bytes():
            raise ValueError("Unchanged Flow configuration resources must retain original bytes")
    _offline_flow_bundle = candidate
    return candidate


@lru_cache(maxsize=1)
def config_bundle() -> ConfigBundle:
    global _bundle_ever_served
    _bundle_ever_served = True
    return _offline_flow_bundle if _offline_flow_bundle is not None else load_config_bundle()


def clear_config_bundle_cache() -> None:
    config_bundle.cache_clear()
