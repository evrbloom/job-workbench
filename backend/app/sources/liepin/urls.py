from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from app.sources.config import site_config

DETAIL_ID_OFFSET = site_config("liepin").detail_id_offset
_DETAIL_PATH = re.compile(r"^/(job|a)/([^/]+)\.shtml$")


def _public_liepin_url(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return None
    hostname = (parsed.hostname or "").lower()
    if hostname != "liepin.com" and not hostname.endswith(".liepin.com"):
        return None
    if not _DETAIL_PATH.fullmatch(parsed.path):
        return None
    return urlunsplit((parsed.scheme or "https", parsed.netloc, parsed.path, "", ""))


def listing_detail_url(source_job_id: str, job_kind: str, value: Any = None) -> str:
    """Return the observed Liepin detail URL for a list item.

    Liepin uses raw list IDs for headhunter pages and a fixed numeric offset for
    enterprise pages. A real public detail URL wins when the list response ever
    starts providing one.
    """

    real_url = _public_liepin_url(value)
    if real_url:
        return real_url
    if job_kind == "1":
        return f"https://www.liepin.com/a/{source_job_id}.shtml"
    if job_kind == "2":
        if source_job_id.isdigit():
            detail_id = int(source_job_id) + DETAIL_ID_OFFSET
            return f"https://www.liepin.com/job/{detail_id}.shtml"
        # Synthetic fixtures use readable IDs; production IDs are numeric.
        return f"https://www.liepin.com/job/{source_job_id}.shtml"
    raise ValueError(f"unknown Liepin jobKind: {job_kind!r}")


def normalize_detail_url(source_job_id: str, value: Any = None) -> str:
    return _public_liepin_url(value) or f"https://www.liepin.com/job/{source_job_id}.shtml"


def list_id_from_detail_url(value: Any) -> str | None:
    url = _public_liepin_url(value)
    if not url:
        return None
    match = _DETAIL_PATH.fullmatch(urlsplit(url).path)
    if not match:
        return None
    kind, detail_id = match.groups()
    if kind == "a":
        return detail_id
    if detail_id.isdigit() and int(detail_id) > DETAIL_ID_OFFSET:
        return str(int(detail_id) - DETAIL_ID_OFFSET)
    return detail_id
