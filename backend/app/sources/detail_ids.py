from __future__ import annotations

import re
from collections.abc import Callable

from app.sources.config import site_config
from app.sources.liepin.urls import list_id_from_detail_url
from app.sources.types import SiteSource


def _configured_detail_id(source: SiteSource, path: str) -> str | None:
    match = re.fullmatch(site_config(source).detail_path_pattern, path)
    return match.group(1) if match and match.lastindex else None


_FROM_DETAIL_PATH: dict[SiteSource, Callable[[str], str | None]] = {
    "boss": lambda path: _configured_detail_id("boss", path),
    "liepin": lambda path: list_id_from_detail_url(f"https://www.liepin.com{path}"),
}


def source_job_id_from_detail_path(source: SiteSource, path: str) -> str | None:
    resolver = _FROM_DETAIL_PATH.get(source)
    return resolver(path) if resolver else None


def validate_standalone_detail_url(source: SiteSource, source_job_id: str, detail_url: str) -> str:
    """Exact public target; never turn an execution identity into arbitrary navigation."""
    from urllib.parse import urlsplit

    config = site_config(source)
    if not isinstance(source_job_id, str) or not source_job_id:
        raise ValueError("invalid standalone detail ID")
    try:
        url = urlsplit(detail_url)
        captured_id = source_job_id_from_detail_path(source, url.path)
        # Some enterprise captures retain the public numeric ID itself.
        direct = source == "liepin" and re.fullmatch(r"/job/([^/]+)\.shtml", url.path)
        valid = (
            url.scheme == "https"
            and any(
                url.hostname == d or (url.hostname or "").endswith("." + d) for d in config.domains
            )
            and url.username is None
            and url.password is None
            and url.port is None
            and not url.query
            and not url.fragment
            and url.netloc == url.hostname
            and (captured_id == source_job_id or direct and direct.group(1) == source_job_id)
        )
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise ValueError("invalid standalone detail URL")
    return url.path


def captured_detail_job_ids(
    source: SiteSource, endpoint_key: str, body, path: str | None
) -> tuple[str, ...]:
    """Protocol extraction only, using the same sanitized fields as site parsers."""
    if not isinstance(path, str) or not path or not isinstance(body, dict):
        return ()
    if endpoint_key == "detail_dom":
        value = body.get("sourceJobId")
    elif source == "boss" and endpoint_key == "detail":
        data = body.get("zpData")
        info = data.get("jobInfo") if isinstance(data, dict) else None
        value = info.get("encryptId") if isinstance(info, dict) else None
    else:
        return ()  # No configured Liepin detail JSON endpoint; DOM is authoritative.
    if not isinstance(value, (str, int)):
        return ()
    raw_id = str(value)
    if source == "liepin" and raw_id == _configured_detail_id(source, path):
        normalized = source_job_id_from_detail_path(source, path)
        return (raw_id, normalized) if normalized else (raw_id,)
    return (raw_id,)
