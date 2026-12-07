from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from app.services.description_parser import split_job_description
from app.services.salary import parse_salary
from app.sources.types import (
    ParsedCapture,
    ParsedCompany,
    ParsedItemFailure,
    ParsedJob,
    ParsedRecruiter,
)

PARSER_VERSION = "job51-v1"
_LOCAL_TIMEZONE = ZoneInfo("Asia/Shanghai")


def _required_text(value: Any, field: str) -> str:
    text = _text(value)
    if not text:
        raise ValueError(f"missing required 51job field: {field}")
    return text


def _text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def _integer(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return None


def _number(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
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
    for candidate in (text, text[:10]):
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_LOCAL_TIMEZONE)
        return parsed.astimezone(UTC)
    return None


def extract_posted_at(raw_item: dict[str, Any]) -> datetime | None:
    return _date(raw_item.get("issueDateString") or raw_item.get("issueDate"))


def _stable_url(value: Any, source_job_id: str) -> str:
    """Return a per-job URL. Tracking parameters are dropped, but generic detail pages
    (``/detail.html?jobid=...``) keep the job ID, otherwise distinct jobs collide."""
    text = _text(value)
    if not text:
        return f"https://jobs.51job.com/{source_job_id}.html"
    parsed = urlsplit(text)
    query = "" if source_job_id in parsed.path else f"jobid={source_job_id}"
    return urlunsplit((parsed.scheme or "https", parsed.netloc, parsed.path, query, ""))


def _headcount(value: Any) -> int | None:
    matched = re.search(r"(\d+)", _text(value) or "")
    return int(matched.group(1)) if matched else None


def _size_min(value: Any) -> int | None:
    matched = re.search(r"(\d+)", _text(value) or "")
    return int(matched.group(1)) if matched else None


def _tier(size_min: int | None) -> str:
    if size_min is None:
        return "unknown"
    if size_min >= 1000:
        return "large"
    if size_min >= 100:
        return "mid"
    return "small"


def _strings(value: Any, *, dict_keys: tuple[str, ...] = ()) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        candidate = _text(item)
        if isinstance(item, dict):
            candidate = next(
                (_text(item.get(key)) for key in dict_keys if _text(item.get(key))), None
            )
        if candidate and candidate not in result:
            result.append(candidate)
    return result


def _company(item: dict[str, Any]) -> ParsedCompany | None:
    source_id = _text(item.get("encCoId")) or _text(item.get("coId"))
    if not source_id:
        return None
    name = _required_text(item.get("fullCompanyName") or item.get("companyName"), "companyName")
    brand_name = _text(item.get("brandName")) or _text(item.get("companyName"))
    industry = (
        _text(item.get("coIndustryText"))
        or _text(item.get("companyIndustryType1Str"))
        or _text(item.get("industryType1Str"))
    )
    size_text = _text(item.get("companySizeString"))
    size_min = _size_min(size_text)
    return ParsedCompany(
        source_company_id=source_id,
        values={
            "name": name,
            "brand_name": brand_name,
            "industry": industry,
            "size_text": size_text,
            "size_min": size_min,
            "stage": _text(item.get("companyTypeString")),
            "is_hidden_name": name.startswith("某"),
            "tier": _tier(size_min),
        },
    )


def _recruiter(item: dict[str, Any]) -> ParsedRecruiter | None:
    source_id = _text(item.get("hrUid"))
    if not source_id:
        return None
    active_text = (
        _text(item.get("activeStatus"))
        or _text(item.get("hrOnlineLabelStatus"))
        or _text(item.get("userInteractionOnlineLabel"))
    )
    return ParsedRecruiter(
        source_recruiter_id=source_id,
        values={
            "name": _text(item.get("hrName")),
            "title": _text(item.get("hrPosition")),
        },
        active_text=active_text,
        is_online=_boolean(item.get("hrIsOnline"))
        if item.get("hrIsOnline") is not None
        else _boolean(item.get("isOnline")),
    )


def _location(item: dict[str, Any]) -> tuple[str | None, str | None, str | None, str | None]:
    detail = item.get("jobAreaLevelDetail")
    area = detail if isinstance(detail, dict) else {}
    city_code = _text(area.get("cityCode")) or _text(item.get("jobAreaCode"))
    city = _text(area.get("cityString")) or _text(item.get("jobAreaString"))
    district = _text(area.get("districtString"))
    business_area = _text(area.get("landMarkString")) or _text(item.get("landmarkString"))
    return city_code, city.removesuffix("市") if city else None, district, business_area


def _common_job_values(
    item: dict[str, Any],
    received_at: datetime,
    *,
    source_job_id: str,
) -> dict[str, Any]:
    city_code, city, district, business_area = _location(item)
    salary_text, salary_min, salary_max, salary_months = parse_salary(
        item.get("provideSalaryString")
    )
    description = split_job_description(_text(item.get("jobDescribe")))
    tags = _strings(item.get("jobTags"))
    for tag in _strings(item.get("jobTagsList"), dict_keys=("jobTagName", "wordText")):
        if tag not in tags:
            tags.append(tag)
    for tag in _strings(item.get("jobKeywordList"), dict_keys=("wordText", "jobTagName")):
        if tag not in tags:
            tags.append(tag)
    benefits = _strings(
        item.get("jobWelfareCodeDataList"), dict_keys=("chineseTitle", "wordText")
    ) or _strings(item.get("jobWelfareAllDataList"), dict_keys=("wordText", "chineseTitle"))
    return {
        "canonical_url": _stable_url(item.get("jobHref"), source_job_id),
        "title": _required_text(item.get("jobName"), "jobName"),
        "company": _required_text(
            item.get("fullCompanyName") or item.get("companyName"), "companyName"
        ),
        "salary_text": salary_text,
        "salary_min": salary_min,
        "salary_max": salary_max,
        "salary_months": salary_months,
        "city_code": city_code,
        "city": city,
        "district": district,
        "business_area": business_area,
        "address": _text(item.get("address")),
        "lat": _number(item.get("lat")),
        "lng": _number(item.get("lon")),
        "experience": _text(item.get("workYearString")),
        "education": _text(item.get("degreeString")),
        "job_type": _text(item.get("jobType")),
        "platform_category": _text(item.get("poscode")),
        "headcount": _headcount(item.get("jobNumString") or item.get("jobRecruitCountText")),
        "posted_at": extract_posted_at(item),
        "tags": tags,
        "skills_json": tags,
        "benefits": benefits,
        "recruiter_name": _text(item.get("hrName")),
        "description": description.description if description else None,
        "responsibilities": description.responsibilities if description else None,
        "requirements": description.requirements if description else None,
        "company_industry": (
            _text(item.get("coIndustryText"))
            or _text(item.get("companyIndustryType1Str"))
            or _text(item.get("industryType1Str"))
        ),
        "company_size": _text(item.get("companySizeString")),
        "capture_method": "api",
        "detail_fetched_at": received_at if description else None,
        "parser_version": PARSER_VERSION,
        "invalid_status": _boolean(item.get("isExpire")),
        "last_seen_at": received_at,
    }


def _parse_search_item(item: dict[str, Any], received_at: datetime) -> ParsedJob:
    source_job_id = _required_text(item.get("jobId"), "jobId")
    return ParsedJob(
        source_job_id=source_job_id,
        values=_common_job_values(item, received_at, source_job_id=source_job_id),
        company=_company(item),
        recruiter=_recruiter(item),
        relation=None,
        raw_item=item,
        is_promoted=bool(_boolean(item.get("isPromotion"))),
    )


def _parse_detail(result: dict[str, Any], received_at: datetime) -> ParsedJob:
    detail = result.get("detailJobInfo")
    recruiter_info = result.get("jobHrInfo")
    pc_detail = result.get("pcdetailJobInfo")
    if not isinstance(detail, dict):
        raise TypeError("51job detail response is missing detailJobInfo")
    recruiter_values = recruiter_info if isinstance(recruiter_info, dict) else {}
    pc_values = pc_detail if isinstance(pc_detail, dict) else {}
    source_job_id = _required_text(detail.get("jobId"), "detailJobInfo.jobId")
    merged = {
        **detail,
        **recruiter_values,
        "encCoId": pc_values.get("encryCompanyId") or detail.get("encCoId"),
        "poscode": pc_values.get("poscode"),
        "jobHref": detail.get("jobHref") or f"https://jobs.51job.com/{source_job_id}.html",
    }
    return ParsedJob(
        source_job_id=source_job_id,
        values=_common_job_values(merged, received_at, source_job_id=source_job_id),
        company=_company(merged),
        recruiter=_recruiter(merged),
        relation=None,
        raw_item=result,
    )


def parse_capture(
    endpoint_key: str,
    body: dict[str, Any] | list[Any],
    received_at: datetime,
) -> ParsedCapture:
    if not isinstance(body, dict):
        raise TypeError("51job response body must be an object")
    if str(body.get("status")) != "1":
        raise ValueError(f"51job response status is not successful: {body.get('status')!r}")
    result = body.get("resultbody")
    if not isinstance(result, dict):
        raise TypeError("51job response is missing resultbody")
    if endpoint_key == "detail":
        return ParsedCapture(items=[_parse_detail(result, received_at)])
    if endpoint_key != "search":
        return ParsedCapture(items=[])
    job = result.get("job")
    if not isinstance(job, dict) or not isinstance(job.get("items"), list):
        raise TypeError("51job search response is missing job.items")
    items = job["items"]
    parsed_items: list[ParsedJob | ParsedItemFailure] = []
    for position, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            parsed_items.append(ParsedItemFailure(position, "job item is not an object", item))
            continue
        try:
            parsed_items.append(_parse_search_item(item, received_at))
        except (TypeError, ValueError) as error:
            parsed_items.append(
                ParsedItemFailure(position, f"{type(error).__name__}: {error}", item)
            )
    total = _integer(job.get("totalCount"))
    if total is None:
        total = _integer(job.get("totalcount"))
    return ParsedCapture(
        items=parsed_items,
        has_more=len(items) >= 20,
        res_count=total,
        total_count=total,
        platform_lid=_text(job.get("requestId") or result.get("requestId")),
    )
