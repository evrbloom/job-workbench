from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from app.models.job import Job

JD_FIELDS = frozenset({"description", "responsibilities", "requirements"})
IMPORTANT_SCALAR_FIELDS = frozenset(
    {
        "salary_text",
        "salary_min",
        "salary_max",
        "salary_months",
        "title",
        "company",
        "city",
        "district",
        "address",
        "lifecycle_status",
    }
)
JD_EXCERPT_CHARS = 200
JD_COMPARE_CHARS = 4_000
JD_IMPORTANT_SIMILARITY = 0.70
JD_IMPORTANT_LENGTH_RATIO = 0.30


def _json_value(value: Any) -> Any:
    if isinstance(value, datetime):
        aware = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        return aware.isoformat()
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    return value


def _normalized_text(value: str | None) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def bounded_text_similarity(left: str | None, right: str | None) -> float:
    """Return a deterministic linear-cost Dice similarity over bounded trigrams."""

    left_text = _normalized_text(left)[:JD_COMPARE_CHARS]
    right_text = _normalized_text(right)[:JD_COMPARE_CHARS]
    if left_text == right_text:
        return 1.0
    if not left_text or not right_text:
        return 0.0

    def grams(value: str) -> set[str]:
        if len(value) < 3:
            return {value}
        return {value[index : index + 3] for index in range(len(value) - 2)}

    left_grams = grams(left_text)
    right_grams = grams(right_text)
    return round(
        2 * len(left_grams & right_grams) / (len(left_grams) + len(right_grams)),
        4,
    )


def _jd_value(value: Any, similarity: float, full_length: int) -> dict[str, Any]:
    text = _normalized_text(value if isinstance(value, str) else None)
    return {
        "excerpt": text[:JD_EXCERPT_CHARS],
        "length": full_length,
        "similarity": similarity,
        "truncated": len(text) > JD_EXCERPT_CHARS,
    }


def capture_job_values(job: Job) -> dict[str, Any]:
    """Copy persisted values before mutation; full JD stays in memory only."""

    return {column.key: getattr(job, column.key) for column in Job.__mapper__.column_attrs}


def snapshot_change_values(
    before: dict[str, Any],
    job: Job,
    changed_fields: list[str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    old_values: dict[str, Any] = {}
    new_values: dict[str, Any] = {}
    jd_changed = bool(set(changed_fields) & JD_FIELDS)
    old_jd = (
        _normalized_text("\n".join(str(before.get(field) or "") for field in sorted(JD_FIELDS)))
        if jd_changed
        else ""
    )
    new_jd = (
        _normalized_text("\n".join(str(getattr(job, field) or "") for field in sorted(JD_FIELDS)))
        if jd_changed
        else ""
    )
    jd_similarity = bounded_text_similarity(old_jd, new_jd) if jd_changed else 1.0
    for field in sorted(set(changed_fields)):
        if field not in before or not hasattr(job, field):
            continue
        old_value = before[field]
        new_value = getattr(job, field)
        if field in JD_FIELDS:
            old_values[field] = _jd_value(old_value, jd_similarity, len(old_jd))
            new_values[field] = _jd_value(new_value, jd_similarity, len(new_jd))
        else:
            old_values[field] = _json_value(old_value)
            new_values[field] = _json_value(new_value)
    return old_values, new_values


def jd_change_is_important(old_value: Any, new_value: Any) -> bool:
    if not isinstance(old_value, dict) or not isinstance(new_value, dict):
        return False
    similarity = new_value.get("similarity")
    old_length = old_value.get("length")
    new_length = new_value.get("length")
    if isinstance(similarity, (float, int)) and similarity < JD_IMPORTANT_SIMILARITY:
        return True
    if not isinstance(old_length, int) or not isinstance(new_length, int):
        return False
    baseline = max(old_length, 1)
    return abs(new_length - old_length) / baseline >= JD_IMPORTANT_LENGTH_RATIO


def change_level(
    old_values: dict[str, Any],
    new_values: dict[str, Any],
) -> str:
    fields = set(old_values) | set(new_values)
    if fields & IMPORTANT_SCALAR_FIELDS:
        return "important"
    if any(
        field in JD_FIELDS and jd_change_is_important(old_values.get(field), new_values.get(field))
        for field in fields
    ):
        return "important"
    return "general"
