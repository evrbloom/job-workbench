from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from app.services.description_parser import split_job_description
from app.services.location import normalize_location
from app.services.salary import parse_salary
from app.sources.types import (
    ParsedCapture,
    ParsedCompany,
    ParsedItemFailure,
    ParsedJob,
    ParsedRecruiter,
)

PARSER_VERSION = "boss-v1"


def extract_posted_at(_raw_item: dict[str, Any]) -> datetime | None:
    # BOSS captures currently do not expose a stable posting/refresh timestamp.
    return None


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"missing required BOSS field: {field}")
    return value.strip()


def _text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def _number(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _integer(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _boolean(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value in (0, 1):
        return bool(value)
    return None


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return list(
        dict.fromkeys(item.strip() for item in value if isinstance(item, str) and item.strip())
    )


def _headcount(value: Any) -> int | None:
    text = _text(value)
    match = re.search(r"(\d+)", text or "")
    return int(match.group(1)) if match else None


def _size_min(value: Any) -> int | None:
    text = _text(value)
    match = re.search(r"(\d+)", text or "")
    return int(match.group(1)) if match else None


def _tier(size_min: int | None) -> str:
    if size_min is None:
        return "unknown"
    if size_min >= 1000:
        return "large"
    if size_min >= 100:
        return "mid"
    return "small"


def _company(source_id: Any, item: dict[str, Any], *, detail: bool) -> ParsedCompany | None:
    source_company_id = _text(source_id)
    if not source_company_id:
        return None
    name = _required_text(item.get("brandName"), "brandName")
    industry = _text(item.get("industryName" if detail else "brandIndustry"))
    size_text = _text(item.get("scaleName" if detail else "brandScaleName"))
    stage = _text(item.get("stageName" if detail else "brandStageName"))
    size_min = _size_min(size_text)
    return ParsedCompany(
        source_company_id=source_company_id,
        values={
            "name": name,
            "brand_name": name,
            "industry": industry,
            "size_text": size_text,
            "size_min": size_min,
            "stage": stage,
            "is_hidden_name": name.startswith("某"),
            "tier": _tier(size_min),
        },
    )


def _recruiter(
    source_id: Any,
    item: dict[str, Any],
    *,
    detail: bool,
) -> ParsedRecruiter | None:
    source_recruiter_id = _text(source_id)
    if not source_recruiter_id:
        return None
    return ParsedRecruiter(
        source_recruiter_id=source_recruiter_id,
        values={
            "name": _text(item.get("name" if detail else "bossName")),
            "title": _text(item.get("title" if detail else "bossTitle")),
        },
        active_text=_text(item.get("activeTimeDesc")) if detail else None,
        is_online=_boolean(item.get("bossOnline")),
    )


def _structured_location(
    *,
    city: Any,
    district: Any = None,
    address: Any = None,
) -> tuple[str | None, str | None, str | None]:
    city_text = _text(city)
    district_text = _text(district)
    address_text = _text(address)
    normalized = normalize_location(city_text, district_text, address_text)
    normalized_city = city_text.removesuffix("市") if city_text else normalized.city
    return normalized_city, district_text or normalized.district, address_text or normalized.address


def _job_url(source_job_id: str) -> str:
    return f"https://www.zhipin.com/job_detail/{source_job_id}.html"


def _parse_search_item(item: dict[str, Any], received_at: datetime) -> ParsedJob:
    source_job_id = _required_text(item.get("encryptJobId"), "encryptJobId")
    company = _company(item.get("encryptBrandId"), item, detail=False)
    recruiter = _recruiter(item.get("encryptBossId"), item, detail=False)
    company_name = _required_text(item.get("brandName"), "brandName")
    city, district, address = _structured_location(
        city=item.get("cityName"), district=item.get("areaDistrict")
    )
    salary_text, salary_min, salary_max, salary_months = parse_salary(item.get("salaryDesc"))
    gps = item.get("gps") if isinstance(item.get("gps"), dict) else {}
    proxy_job = _integer(item.get("proxyJob"))
    gold_hunter = _integer(item.get("goldHunter"))
    anonymous_code = _integer(item.get("anonymous"))
    is_agency = proxy_job == 1 or (anonymous_code is not None and anonymous_code != 0)
    values = {
        "canonical_url": _job_url(source_job_id),
        "title": _required_text(item.get("jobName"), "jobName"),
        "company": company_name,
        "salary_text": salary_text,
        "salary_min": salary_min,
        "salary_max": salary_max,
        "salary_months": salary_months,
        "city_code": _text(item.get("city")),
        "city": city,
        "district": district,
        "business_area": _text(item.get("businessDistrict")),
        "address": address,
        "lat": _number(gps.get("latitude")),
        "lng": _number(gps.get("longitude")),
        "experience": _text(item.get("jobExperience")),
        "education": _text(item.get("jobDegree")),
        "job_type": _text(item.get("jobType")),
        "tags": _string_list(item.get("jobLabels")),
        "skills_json": _string_list(item.get("skills")),
        "benefits": _string_list(item.get("welfareList")),
        "recruiter_name": _text(item.get("bossName")),
        "company_industry": _text(item.get("brandIndustry")),
        "company_size": _text(item.get("brandScaleName")),
        "capture_method": "api",
        "parser_version": PARSER_VERSION,
        "is_agency": is_agency,
        "subtype": "headhunter" if gold_hunter == 1 else ("agency" if is_agency else None),
        "anonymous_code": anonymous_code,
        "job_valid_status": _integer(item.get("jobValidStatus")),
        "last_seen_at": received_at,
    }
    lid = _text(item.get("lid"))
    rank_match = re.search(r"\.search\.(\d+)$", lid or "")
    return ParsedJob(
        source_job_id,
        values,
        company,
        recruiter,
        None,
        item,
        platform_rank=int(rank_match.group(1)) if rank_match else None,
        is_promoted=bool(item.get("showTopPosition")),
    )


def _parse_detail(data: dict[str, Any], received_at: datetime) -> ParsedJob:
    job_info = data.get("jobInfo")
    boss_info = data.get("bossInfo")
    brand_info = data.get("brandComInfo")
    if (
        not isinstance(job_info, dict)
        or not isinstance(boss_info, dict)
        or not isinstance(brand_info, dict)
    ):
        raise TypeError("BOSS detail response is missing jobInfo/bossInfo/brandComInfo")
    source_job_id = _required_text(job_info.get("encryptId"), "jobInfo.encryptId")
    company = _company(brand_info.get("encryptBrandId"), brand_info, detail=True)
    recruiter = _recruiter(job_info.get("encryptUserId"), boss_info, detail=True)
    company_name = _required_text(brand_info.get("brandName"), "brandComInfo.brandName")
    city, district, address = _structured_location(
        city=job_info.get("locationName"), address=job_info.get("address")
    )
    salary_text, salary_min, salary_max, salary_months = parse_salary(job_info.get("salaryDesc"))
    parsed_description = split_job_description(_text(job_info.get("postDescription")))
    relation_info = data.get("relationInfo") if isinstance(data.get("relationInfo"), dict) else {}
    apply_info = (
        data.get("atsOnlineApplyInfo") if isinstance(data.get("atsOnlineApplyInfo"), dict) else {}
    )
    relation = (
        bool(_boolean(relation_info.get("interestJob"))),
        bool(_boolean(apply_info.get("alreadyApply"))),
    )
    proxy_job = _integer(job_info.get("proxyJob"))
    anonymous_code = _integer(job_info.get("anonymous"))
    is_agency = proxy_job == 1 or (anonymous_code is not None and anonymous_code != 0)
    values = {
        "canonical_url": _job_url(source_job_id),
        "title": _required_text(job_info.get("jobName"), "jobInfo.jobName"),
        "company": company_name,
        "salary_text": salary_text,
        "salary_min": salary_min,
        "salary_max": salary_max,
        "salary_months": salary_months,
        "city_code": _text(job_info.get("location")),
        "city": city,
        "district": district,
        "address": address,
        "lat": _number(job_info.get("latitude")),
        "lng": _number(job_info.get("longitude")),
        "experience": _text(job_info.get("experienceName")),
        "education": _text(job_info.get("degreeName")),
        "job_type": _text(job_info.get("jobType")),
        "platform_category": _text(job_info.get("positionName")),
        "headcount": _headcount(job_info.get("recruitmentCountDesc")),
        "skills_json": _string_list(job_info.get("showSkills")),
        "recruiter_name": _text(boss_info.get("name")),
        "description": parsed_description.description if parsed_description else None,
        "responsibilities": parsed_description.responsibilities if parsed_description else None,
        "requirements": parsed_description.requirements if parsed_description else None,
        "company_industry": _text(brand_info.get("industryName")),
        "company_size": _text(brand_info.get("scaleName")),
        "capture_method": "api",
        "detail_fetched_at": received_at,
        "parser_version": PARSER_VERSION,
        "is_agency": is_agency,
        "anonymous_code": anonymous_code,
        "invalid_status": _boolean(job_info.get("invalidStatus")),
        "job_status_desc": _text(job_info.get("jobStatusDesc")),
        "last_seen_at": received_at,
    }
    return ParsedJob(source_job_id, values, company, recruiter, relation, data)


def _parse_detail_dom(data: dict[str, Any], received_at: datetime) -> ParsedJob:
    source_job_id = _required_text(data.get("sourceJobId"), "sourceJobId")
    company_name = _required_text(data.get("company"), "company")
    city, district, address = _structured_location(
        city=data.get("city"), district=data.get("district")
    )
    salary_text, salary_min, salary_max, salary_months = parse_salary(data.get("salaryText"))
    values = {
        "canonical_url": _job_url(source_job_id),
        "title": _required_text(data.get("title"), "title"),
        "company": company_name,
        "salary_text": salary_text,
        "salary_min": _number(data.get("salaryMin")) or salary_min,
        "salary_max": _number(data.get("salaryMax")) or salary_max,
        "salary_months": _integer(data.get("salaryMonths")) or salary_months,
        "city": city,
        "district": district,
        "address": address,
        "experience": _text(data.get("experience")),
        "education": _text(data.get("education")),
        "tags": _string_list(data.get("tags")),
        "benefits": _string_list(data.get("benefits")),
        "description": _text(data.get("description")),
        "responsibilities": _text(data.get("responsibilities")),
        "requirements": _text(data.get("requirements")),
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
        raise TypeError("BOSS response body must be an object")
    if endpoint_key == "detail_dom":
        return ParsedCapture(items=[_parse_detail_dom(body, received_at)])
    if body.get("code") != 0:
        raise ValueError(f"BOSS response code is not successful: {body.get('code')!r}")
    data = body.get("zpData")
    if not isinstance(data, dict):
        raise TypeError("BOSS response is missing zpData")
    if endpoint_key == "search":
        items = data.get("jobList")
        if not isinstance(items, list):
            raise ValueError("BOSS search response is missing jobList")
        parsed_items: list[ParsedJob | ParsedItemFailure] = []
        for position, item in enumerate(items, start=1):
            if not isinstance(item, dict):
                parsed_items.append(
                    ParsedItemFailure(position, "jobList item is not an object", item)
                )
                continue
            try:
                parsed_items.append(_parse_search_item(item, received_at))
            except (TypeError, ValueError) as error:
                parsed_items.append(
                    ParsedItemFailure(position, f"{type(error).__name__}: {error}", item)
                )
        return ParsedCapture(
            items=parsed_items,
            has_more=_boolean(data.get("hasMore")),
            total_count=_integer(data.get("totalCount")),
            platform_lid=_text(data.get("lid")),
        )
    if endpoint_key == "detail":
        return ParsedCapture(items=[_parse_detail(data, received_at)])
    return ParsedCapture(items=[])
