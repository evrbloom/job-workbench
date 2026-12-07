"""Bounded, value-free diagnostics for rejected execution evidence."""

import logging
from collections import Counter

logger = logging.getLogger("job_hunter.services.search_capture")
_late_counts: Counter[tuple[str, str]] = Counter()


def rejected(source: str, reason: str, fields: list[str], *, active: bool) -> None:
    if active:
        logger.warning(
            "capture.execution_rejected",
            extra={
                "source": source,
                "reason": reason,
                "fields": fields,
                "count": 1,
            },
        )
        return
    key = (source, reason)
    _late_counts[key] += 1
    count = _late_counts[key]
    if count == 1 or count % 100 == 0:
        logger.debug(
            "capture.late_ignored",
            extra={
                "source": source,
                "reason": reason,
                "count": count,
            },
        )
