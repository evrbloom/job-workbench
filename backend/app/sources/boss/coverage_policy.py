from __future__ import annotations

from collections import Counter
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.job import Job
from app.services.query_relations import ids

EXPERIENCE_OPTIONS = (
    "在校生",
    "应届生",
    "经验不限",
    "1年以内",
    "1-3年",
    "3-5年",
    "5-10年",
    "10年以上",
)


def experience_label(filters: dict[str, Any], session: Session, job_ids: set[int]) -> str | None:
    if set(filters) != {"experience"} or not job_ids:
        return None
    labels = Counter(
        label
        for label in session.scalars(select(Job.experience).where(Job.id.in_(ids(job_ids))))
        if label
    )
    if not labels:
        return None
    label, count = labels.most_common(1)[0]
    return label if count / sum(labels.values()) >= 0.8 else None
