from __future__ import annotations

import re
from typing import Any

_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_UNIT = r"[Kk千万元]"
_PERIOD_PREFIX = r"(?:(?:年薪|月薪|日薪|时薪)\s*)?"
_PERIOD_SUFFIX = r"(?:\s*(?:/(?:月|年|天|小时|时)|每(?:月|年|天|小时)|年薪|月薪))?"
_MONTHS_SUFFIX = r"(?:\s*[·・]\s*(?P<months>\d+)\s*薪)?"
_RANGE = re.compile(
    rf"^{_PERIOD_PREFIX}"
    rf"(?P<minimum>{_NUMBER})\s*(?P<minimum_unit>{_UNIT}?)\s*-\s*"
    rf"(?P<maximum>{_NUMBER})\s*(?P<maximum_unit>{_UNIT}?)"
    rf"{_PERIOD_SUFFIX}{_MONTHS_SUFFIX}$",
    re.IGNORECASE,
)
_SINGLE = re.compile(
    rf"^{_PERIOD_PREFIX}"
    rf"(?P<value>{_NUMBER})\s*(?P<unit>{_UNIT})"
    rf"{_PERIOD_SUFFIX}{_MONTHS_SUFFIX}$",
    re.IGNORECASE,
)
_MONTHS = re.compile(r"[·・]\s*(\d+)\s*薪", re.IGNORECASE)


def _text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def _parse_number(raw: str) -> float:
    return float(raw.replace(",", ""))


def _unit_factor(unit: str) -> float:
    if unit == "万":
        return 10.0
    if unit == "元":
        return 0.001
    return 1.0


def _monthly(value: float, unit: str, period: str) -> float:
    monthly = value * _unit_factor(unit)
    if period == "year":
        monthly /= 12
    elif period == "day":
        monthly *= 21.75
    elif period == "hour":
        monthly *= 8 * 21.75
    return round(monthly, 2)


def parse_salary(
    value: Any,
) -> tuple[str | None, float | None, float | None, int | None]:
    """Parse a public salary label into K/month while preserving its source text."""
    text = _text(value)
    if not text:
        return None, None, None, None

    months_match = _MONTHS.search(text)
    months = int(months_match.group(1)) if months_match else None
    if "面议" in text:
        return text, None, None, months

    normalized = (
        text.replace("–", "-").replace("—", "-").replace("至", "-").replace("~", "-").strip()
    )
    normalized = re.sub(r"\s*/\s*", "/", normalized)
    if (
        "/小时" in normalized
        or "/时" in normalized
        or "每小时" in normalized
        or normalized.startswith("时薪")
    ):
        period = "hour"
    elif "/天" in normalized or "每天" in normalized or normalized.startswith("日薪"):
        period = "day"
    elif "/年" in normalized or "每年" in normalized or "年薪" in normalized:
        period = "year"
    else:
        period = "month"

    range_match = _RANGE.fullmatch(normalized)
    if range_match:
        minimum_unit = range_match.group("minimum_unit")
        maximum_unit = range_match.group("maximum_unit")
        if not minimum_unit and not maximum_unit:
            return text, None, None, months
        if not minimum_unit:
            minimum_unit = maximum_unit
        if not maximum_unit:
            maximum_unit = minimum_unit
        minimum = _monthly(_parse_number(range_match.group("minimum")), minimum_unit, period)
        maximum = _monthly(_parse_number(range_match.group("maximum")), maximum_unit, period)
        if minimum > maximum:
            return text, None, None, months
        return text, minimum, maximum, months

    single_match = _SINGLE.fullmatch(normalized)
    if single_match:
        amount = _monthly(
            _parse_number(single_match.group("value")), single_match.group("unit"), period
        )
        return text, amount, amount, months

    return text, None, None, months
