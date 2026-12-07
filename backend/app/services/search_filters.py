from typing import Any

from app.sources.coverage_policy import normalize_filters as normalize_site_filters
from app.sources.types import SiteSource


def _nonempty(value: Any) -> Any:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, list):
        filtered = [item for item in value if _nonempty(item) is not None]
        return filtered or None
    return value


def normalized_filters(source: SiteSource, filters: dict[str, Any] | None) -> dict[str, Any]:
    result = {
        key: normalized
        for key, value in (filters or {}).items()
        if (normalized := _nonempty(value)) is not None
    }
    return normalize_site_filters(source, result)
