from __future__ import annotations

import re
from typing import Any

_NUMBER = r"\d+(?:\.\d+)?"
_UNIT = r"[Kk千万元]?"
_RANGE = re.compile(
    rf"(?P<minimum>{_NUMBER})\s*(?P<minimum_unit>{_UNIT})\s*-\s*"
    rf"(?P<maximum>{_NUMBER})\s*(?P<maximum_unit>{_UNIT})"
)
_SINGLE = re.compile(rf"(?P<value>{_NUMBER})\s*(?P<unit>[Kk千万]|元)")
_MONTHS = re.compile(r"[·・]\s*(\d+)\s*薪", re.IGNORECASE)


def _text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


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

    normalized = text.replace("–", "-").replace("—", "-").replace("至", "-")
    if "/小时" in normalized or "/时" in normalized or "每小时" in normalized:
        period = "hour"
    elif "/天" in normalized or "每天" in normalized:
        period = "day"
    elif "/年" in normalized or "每年" in normalized or "年薪" in normalized:
        period = "year"
    else:
        period = "month"

    range_match = _RANGE.search(normalized)
    if range_match:
        minimum_unit = range_match.group("minimum_unit")
        maximum_unit = range_match.group("maximum_unit")
        if not minimum_unit:
            minimum_unit = maximum_unit
        if not maximum_unit:
            maximum_unit = minimum_unit
        minimum = _monthly(float(range_match.group("minimum")), minimum_unit, period)
        maximum = _monthly(float(range_match.group("maximum")), maximum_unit, period)
        return text, minimum, maximum, months

    single_match = _SINGLE.search(normalized)
    if single_match:
        amount = _monthly(float(single_match.group("value")), single_match.group("unit"), period)
        return text, amount, amount, months

    return text, None, None, months
