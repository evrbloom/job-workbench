from __future__ import annotations

import re
from functools import cache
from typing import Literal

from app.services.search_plan import load_search_plan

TitleRelevance = Literal["title_p0", "title_p1", "title_p2", "title_ai", "title_none"]

TITLE_RELEVANCE_RANK: dict[TitleRelevance, int] = {
    "title_p0": 0,
    "title_p1": 1,
    "title_p2": 2,
    "title_ai": 3,
    "title_none": 4,
}

AI_SIGNALS = (
    "大模型",
    "llm",
    "agent",
    "智能体",
    "aigc",
    "rag",
    "ai",
    "人工智能",
    "算法",
    "机器学习",
    "深度学习",
)


@cache
def _fragments(term: str) -> tuple[str, ...]:
    """Split mixed terms so words may have text inserted between them.

    For example, ``Python开发`` becomes ``("python", "开发")`` and therefore
    matches ``Python软件开发工程师`` without weakening pure Chinese phrases.
    """

    return tuple(
        part.casefold() for part in re.findall(r"[A-Za-z0-9+#.]+|[\u4e00-\u9fff]+", term) if part
    )


def title_matches_term(title: str, term: str) -> bool:
    value = title.casefold()
    position = 0
    for fragment in _fragments(term):
        start = value.find(fragment, position)
        if start < 0:
            return False
        end = start + len(fragment)
        # Avoid treating an English abbreviation inside another English word as
        # a signal (for example, the "ai" in "training").
        if fragment.isascii() and fragment.isalnum():
            if start > 0 and value[start - 1].isascii() and value[start - 1].isalnum():
                return False
            if end < len(value) and value[end].isascii() and value[end].isalnum():
                return False
        position = end
    return bool(_fragments(term))


@cache
def _terms_by_priority(source: str) -> dict[str, tuple[str, ...]]:
    result: dict[str, list[str]] = {"p0": [], "p1": [], "p2": []}
    seen: dict[str, set[str]] = {"p0": set(), "p1": set(), "p2": set()}
    for entry in load_search_plan():
        if entry.source != source or entry.priority not in result:
            continue
        key = entry.identity_term.casefold()
        if key not in seen[entry.priority]:
            seen[entry.priority].add(key)
            result[entry.priority].append(entry.identity_term)
    return {priority: tuple(terms) for priority, terms in result.items()}


def title_relevance(title: str, source: str) -> TitleRelevance:
    for priority, relevance in (
        ("p0", "title_p0"),
        ("p1", "title_p1"),
        ("p2", "title_p2"),
    ):
        if any(title_matches_term(title, term) for term in _terms_by_priority(source)[priority]):
            return relevance  # type: ignore[return-value]
    if any(title_matches_term(title, signal) for signal in AI_SIGNALS):
        return "title_ai"
    return "title_none"
