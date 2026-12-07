from __future__ import annotations

from dataclasses import dataclass

from app.config_bundle import CityScope, SiteScope, config_bundle
from app.models.job import Job


@dataclass(frozen=True)
class LocationOption:
    key: str
    label: str
    kind: str


class ScopeService:
    """Resolved city/location policy; platform codes stay protocol-owned."""

    def scope(self, source: str) -> SiteScope:
        return config_bundle().site_scope(source)

    def primary_city(self, source: str) -> CityScope:
        policy = self.scope(source)
        try:
            return policy.cities[policy.primary_city]
        except KeyError as error:
            raise ValueError(f"site has no enabled primary city: {source}") from error

    def enabled_cities(self, source: str) -> tuple[CityScope, ...]:
        return tuple(self.scope(source).cities.values())

    def city_code(self, source: str, city_key: str) -> str:
        try:
            return self.scope(source).cities[city_key].code
        except KeyError as error:
            raise ValueError(f"unknown enabled city: {source}/{city_key}") from error

    def is_allowed_location(self, job: Job, policy=None) -> bool:
        policy = policy or config_bundle().shared_match_scope()
        city = job.city or ""
        if any(city.startswith(item.label) for item in policy.cities.values()):
            return True
        text = " ".join((job.city or "", job.address or "", job.title)).casefold()
        return any(term.casefold() in text for term in policy.automation_remote_terms)

    def is_exact_primary_or_remote(self, job: Job) -> bool:
        policy = config_bundle().shared_match_scope()
        city = job.city or ""
        if any(city == item.label for item in policy.cities.values()):
            return True
        text = " ".join((job.city or "", job.address or "", job.title)).casefold()
        return any(term.casefold() in text for term in policy.automation_remote_terms)

    def is_non_agency(self, job: Job) -> bool:
        flags = self.scope(job.source).excluded_employment_flags
        return (
            not job.is_agency
            and job.subtype not in {"agency", "headhunter"}
            and not flags.intersection(job.exclude_flags_json or [])
        )

    def matches_location(self, job: Job, location_key: str) -> bool:
        policy = config_bundle().shared_match_scope()
        text = " ".join(
            value for value in (job.city, job.district, job.title, job.description) if value
        )
        if location_key == policy.remote_key:
            # Preserve the dashboard's former remote filter exactly.
            return any(term in text for term in policy.remote_terms[:2])
        city = policy.cities.get(location_key)
        if city is None:
            return False
        return city.label in text

    def location_options(self) -> tuple[LocationOption, ...]:
        cities: dict[str, LocationOption] = {}
        remote: LocationOption | None = None
        for source, site in config_bundle().resolved_sites.items():
            if not site["enabled"]:
                continue
            policy = self.scope(source)
            for city in policy.cities.values():
                current = cities.get(city.key)
                option = LocationOption(city.key, city.label, "city")
                if current is not None and current.label != option.label:
                    raise ValueError(f"conflicting city labels: {city.key}")
                cities[city.key] = option
            option = LocationOption(policy.remote_key, policy.remote_label, "remote")
            if remote is not None and remote != option:
                raise ValueError("conflicting remote location options")
            remote = option
        return (*cities.values(), *((remote,) if remote else ()))

    def valid_location_key(self, value: str) -> bool:
        return value in {option.key for option in self.location_options()}


scope_service = ScopeService()
