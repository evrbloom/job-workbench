from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from app.services.description_parser import split_job_description
from app.services.salary import parse_salary
from app.sources.liepin.urls import listing_detail_url, normalize_detail_url
from app.sources.types import ParsedCapture, ParsedCompany, ParsedItemFailure, ParsedJob

PARSER_VERSION = "liepin-v2"
_LOCAL_TIMEZONE = ZoneInfo("Asia/Shanghai")


def _text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def _required_text(value: Any, field: str) -> str:
    text = _text(value)
    if not text:
        raise ValueError(f"missing required Liepin field: {field}")
    return text


def _integer(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    text = _text(value)
    return int(text) if text and text.isdigit() else None


def _number(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = _text(value)
    try:
        return float(text) if text else None
    except ValueError:
        return None


def _boolean(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value in (0, "0"):
        return False
    if value in (1, "1"):
        return True
    return None


def _date(value: Any) -> datetime | None:
    text = _text(value)
    if not text:
        return None
    candidates = [text]
    if re.fullmatch(r"\d{14}", text):
        candidates.insert(
            0, f"{text[:4]}-{text[4:6]}-{text[6:8]}T{text[8:10]}:{text[10:12]}:{text[12:]}"
        )
    for candidate in candidates:
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_LOCAL_TIMEZONE)
        return parsed.astimezone(UTC)
    return None


def extract_posted_at(raw_item: dict[str, Any]) -> datetime | None:
    return _date(raw_item.get("date"))


def _strings(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        text = _text(item)
        if text and text not in result:
            result.append(text)
    return result


def _combined_strings(item: dict[str, Any], *keys: str) -> list[str]:
    result: list[str] = []
    for key in keys:
        for value in _strings(item.get(key)):
            if value not in result:
                result.append(value)
    return result


def _size_min(value: Any) -> int | None:
    match = re.search(r"(\d+)", _text(value) or "")
    return int(match.group(1)) if match else None


def _tier(size_min: int | None) -> str:
    if size_min is None:
        return "unknown"
    if size_min >= 1000:
        return "large"
    if size_min >= 100:
        return "mid"
    return "small"


def _location(value: Any) -> tuple[str | None, str | None]:
    text = _text(value)
    if not text:
        return None, None
    parts = [part.strip() for part in re.split(r"[-·]", text) if part.strip()]
    city = parts[0].removesuffix("市") if parts else None
    district = parts[1] if len(parts) > 1 else None
    return city, district


def _company(item: dict[str, Any]) -> ParsedCompany | None:
    source_id = _text(item.get("companyId"))
    name = _text(item.get("company"))
    if not source_id or not name:
        return None
    size_text = _text(item.get("compScale"))
    size_min = _size_min(size_text)
    return ParsedCompany(
        source_company_id=source_id,
        values={
            "name": name,
            "brand_name": name,
            "industry": _text(item.get("industry")),
            "size_text": size_text,
            "size_min": size_min,
            "stage": _text(item.get("compStage")),
            "is_hidden_name": name.startswith("某"),
            "tier": _tier(size_min),
        },
    )


def _parse_search_item(item: dict[str, Any], received_at: datetime) -> ParsedJob:
    source_job_id = _required_text(item.get("jobId"), "jobId")
    job_kind = _required_text(item.get("jobKind"), "jobKind")
    company = _required_text(item.get("company"), "company")
    city, district = _location(item.get("dq"))
    salary_text, salary_min, salary_max, salary_months = parse_salary(item.get("salary"))
    skills = _strings(item.get("jobLabels"))
    tags = _combined_strings(
        item,
        "jobLabels",
        "jobCardTags",
        "topTags",
        "bottomTags",
        "userTags",
    )
    benefits = _strings(item.get("sellingPointList"))
    observed_url = item.get("jobUrl") or item.get("jobLink") or item.get("url")
    generated_url = listing_detail_url(source_job_id, job_kind)
    canonical_url = listing_detail_url(source_job_id, job_kind, observed_url)
    values = {
        "canonical_url": canonical_url,
        "title": _required_text(item.get("title"), "title"),
        "company": company,
        "salary_text": salary_text,
        "salary_min": salary_min,
        "salary_max": salary_max,
        "salary_months": salary_months,
        "city_code": _text(item.get("dqCode")),
        "city": city,
        "district": district,
        "experience": _text(item.get("requireWorkYears")),
        "education": _text(item.get("requireEduLevel")),
        "job_type": job_kind,
        "posted_at": extract_posted_at(item),
        "tags": tags,
        "skills_json": skills,
        "benefits": benefits,
        "recruiter_name": _text(item.get("recruiterName")),
        "company_industry": _text(item.get("industry")),
        "company_size": _text(item.get("compScale")),
        "capture_method": "api",
        "parser_version": PARSER_VERSION,
        "last_seen_at": received_at,
    }
    promoted = bool(_boolean(item.get("advViewFlag"))) or bool(_boolean(item.get("isTopJob")))
    applied = _boolean(item.get("isApply"))
    return ParsedJob(
        source_job_id=source_job_id,
        values=values,
        company=_company(item),
        recruiter=None,
        relation=(False, applied) if applied is not None else None,
        raw_item=item,
        is_promoted=promoted,
        anomalies=("liepin_detail_url_mismatch",) if canonical_url != generated_url else (),
    )


def _parse_detail_dom(data: dict[str, Any], received_at: datetime) -> ParsedJob:
    source_job_id = _required_text(data.get("sourceJobId"), "sourceJobId")
    description = split_job_description(_text(data.get("description")))
    salary_text, salary_min, salary_max, salary_months = parse_salary(data.get("salaryText"))
    values = {
        "canonical_url": normalize_detail_url(source_job_id, data.get("canonicalUrl")),
        "title": _required_text(data.get("title"), "title"),
        "company": _required_text(data.get("company"), "company"),
        "salary_text": salary_text,
        "salary_min": _number(data.get("salaryMin")) or salary_min,
        "salary_max": _number(data.get("salaryMax")) or salary_max,
        "salary_months": _integer(data.get("salaryMonths")) or salary_months,
        "city": _text(data.get("city")),
        "district": _text(data.get("district")),
        "experience": _text(data.get("experience")),
        "education": _text(data.get("education")),
        "tags": _strings(data.get("tags")),
        "skills_json": _strings(data.get("tags")),
        "benefits": _strings(data.get("benefits")),
        "description": description.description if description else None,
        "responsibilities": description.responsibilities if description else None,
        "requirements": description.requirements if description else None,
        "company_industry": _text(data.get("companyIndustry")),
        "company_size": _text(data.get("companySize")),
        "capture_method": "dom",
        "detail_fetched_at": received_at,
        "parser_version": PARSER_VERSION,
        "last_seen_at": received_at,
    }
    return ParsedJob(source_job_id, values, None, None, None, data)


def parse_capture(
    endpoint_key: str,
    body: dict[str, Any] | list[Any],
    received_at: datetime,
) -> ParsedCapture:
    if not isinstance(body, dict):
        raise TypeError("Liepin response body must be an object")
    if endpoint_key == "detail_dom":
        return ParsedCapture(items=[_parse_detail_dom(body, received_at)])
    if str(body.get("flag")) != "1":
        raise ValueError(f"Liepin response flag is not successful: {body.get('flag')!r}")
    if endpoint_key != "search":
        return ParsedCapture(items=[])
    data = body.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("soJobForms"), list):
        raise TypeError("Liepin search response is missing data.soJobForms")
    parsed_items: list[ParsedJob | ParsedItemFailure] = []
    for position, item in enumerate(data["soJobForms"], start=1):
        if not isinstance(item, dict):
            parsed_items.append(ParsedItemFailure(position, "job item is not an object", item))
            continue
        try:
            parsed_items.append(_parse_search_item(item, received_at))
        except (TypeError, ValueError) as error:
            parsed_items.append(
                ParsedItemFailure(position, f"{type(error).__name__}: {error}", item)
            )
    total = _integer(data.get("totalcnt"))
    return ParsedCapture(items=parsed_items, res_count=total, total_count=total)
