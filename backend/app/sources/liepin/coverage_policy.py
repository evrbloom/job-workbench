from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

EXPERIENCE_CODES = {
    "0-0": "1年以内",
    "1-2": "1-3年",
    "3-4": "3-5年",
    "5-9": "5-10年",
    "10-100": "10年以上",
}
EXPERIENCE_OPTIONS = tuple(EXPERIENCE_CODES.values())


def normalize_filters(filters: dict[str, Any]) -> dict[str, Any]:
    result = dict(filters)
    result.pop("sortFlag", None)
    if result.get("workYearCodes") in ("0", ["0"]):
        result.pop("workYearCodes")
    salary_low = str(result.get("salarylow", "0"))
    salary_high = str(result.get("salaryhigh", "999"))
    if salary_low in {"0", "0.0"} and salary_high in {"999", "999.0"}:
        result.pop("salarylow", None)
        result.pop("salaryhigh", None)
    return result


def experience_label(filters: dict[str, Any], _session: Session, _job_ids: set[int]) -> str | None:
    if set(filters) != {"workYearCodes"}:
        return None
    value = filters["workYearCodes"]
    code = value[0] if isinstance(value, list) and len(value) == 1 else value
    return EXPERIENCE_CODES.get(str(code))
