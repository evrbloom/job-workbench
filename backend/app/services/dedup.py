from __future__ import annotations

import hashlib
import re
import unicodedata
from urllib.parse import urlsplit, urlunsplit

from app.sources.config import site_config


def canonicalize_url(url: str) -> str:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    hostname = (parsed.hostname or "").lower()
    port = f":{parsed.port}" if parsed.port else ""
    path = re.sub(r"/{2,}", "/", parsed.path).rstrip("/") or "/"
    return urlunsplit((scheme, f"{hostname}{port}", path, "", ""))


def normalize_text(value: str | None) -> str:
    normalized = unicodedata.normalize("NFKC", value or "").casefold()
    return re.sub(r"\s+", "", normalized)


def job_fingerprint(*, company: str, title: str, city: str | None) -> str:
    payload = "\x1f".join([normalize_text(company), normalize_text(title), normalize_text(city)])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def description_hash(description: str | None) -> str | None:
    if not description:
        return None
    return hashlib.sha256(normalize_text(description).encode("utf-8")).hexdigest()


def source_job_id_from_url(source: str, url: str) -> str | None:
    pattern = site_config(source).detail_path_pattern
    if not pattern:
        return None
    match = re.search(pattern, urlsplit(url).path)
    return match.group(1) if match else None
