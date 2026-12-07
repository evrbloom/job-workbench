from __future__ import annotations


def ramp_toward_faster(
    current: int,
    *,
    fastest: int,
    step: int,
    faster_when_higher: bool,
    memory_boundary: int | None = None,
) -> int:
    """Move one clean-window step toward the fastest currently permitted value."""

    if faster_when_higher:
        limit = min(fastest, memory_boundary) if memory_boundary is not None else fastest
        return min(limit, current + step)
    limit = max(fastest, memory_boundary) if memory_boundary is not None else fastest
    return max(limit, current - step)


def risk_memory_boundary(
    current: int, *, step: int, safer_limit: int, faster_when_higher: bool
) -> int:
    """Forbid returning to the value that triggered risk during the memory window."""

    return (
        max(safer_limit, current - step) if faster_when_higher else max(safer_limit, current + step)
    )


def backoff_for_risk(
    current: int,
    *,
    safer_limit: int,
    kind: str,
    faster_when_higher: bool,
    verification_multiplier: int = 2,
    hard_multiplier: int = 3,
) -> int:
    """Apply the shared verification-vs-hard-risk backoff shape."""

    verification = kind == "verification"
    if faster_when_higher:
        return max(safer_limit, current // verification_multiplier) if verification else safer_limit
    multiplier = verification_multiplier if verification else hard_multiplier
    return max(safer_limit, current * multiplier)
