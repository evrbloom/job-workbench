"""Native request evidence, separate from navigation URL construction."""

from urllib.parse import parse_qs, urlsplit

from app.schemas import CaptureInput
from app.services.search_models import PlanTask
from app.sources.config import site_config


def same_param(actual: object, expected: object) -> bool:
    # Native bodies can encode a single scalar as [value]; duplicates still differ.
    def values(value: object) -> list[object]:
        return list(value) if isinstance(value, (list, tuple)) else [value]

    return values(actual) == values(expected)


def matches_contract(
    capture: CaptureInput,
    plan: PlanTask,
    mismatches: list[str] | None = None,
) -> bool:
    def reject(*fields: str) -> bool:
        if mismatches is not None:
            mismatches.extend(fields)
        return False

    config = site_config(capture.source)
    identity = plan.identity
    params = capture.sanitized_params
    city_keys = config.request_city_params
    present = [key for key in city_keys if key in params]
    if present:
        if any(not same_param(params[key], identity.city_code) for key in present):
            return reject(*city_keys)
    elif config.city_evidence != "bound_page_url":
        return reject(*city_keys)
    if config.city_evidence == "bound_page_url":
        # The extension only attaches a tuple after flowPageReady validates the
        # document URL. Check that same scope here too, including duplicate keys.
        actual, expected = urlsplit(capture.page_url or ""), urlsplit(plan.url)
        if (
            actual.scheme != expected.scheme
            or actual.netloc != expected.netloc
            or actual.path != expected.path
            or actual.fragment
            or parse_qs(actual.query, keep_blank_values=True)
            != parse_qs(expected.query, keep_blank_values=True)
        ):
            return reject("page_url")
    wanted = {
        config.query_param: identity.query,
        **identity.model_dump(mode="json")["staticParams"],
        **identity.model_dump(mode="json")["filters"],
    }
    if identity.sort != "default":
        wanted["sortFlag"] = identity.sort
    if any(not same_param(params.get(key), value) for key, value in wanted.items()):
        return reject(
            *(key for key, value in wanted.items() if not same_param(params.get(key), value))
        )
    if config.native_page_size and not same_param(
        params.get("pageSize"), str(config.native_page_size)
    ):
        return reject("pageSize")
    sort = params.get("sortFlag", identity.sort)
    if not same_param(sort, identity.sort) and not (
        identity.sort == "default"
        and same_param(sort, config.request_defaults.get("sortFlag", "default"))
    ):
        return reject("sortFlag")
    # Defaults are exact values, never an exemption for arbitrary native filters.
    allowed = set(wanted) | set(city_keys) | config.pagination_params
    for key, value in params.items():
        if key in allowed or value in (None, "", []):
            continue
        if key in config.request_defaults and same_param(value, config.request_defaults[key]):
            continue
        if key in config.non_filter_params and key != "sortFlag":
            continue
        if key == "sortFlag" and same_param(value, identity.sort):
            continue
        return reject("unexpected_filter")
    return True
