from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, TypeAlias

SearchSource: TypeAlias = Literal["boss", "job51", "liepin"]
SiteSource: TypeAlias = Literal["boss", "job51", "liepin", "zhaopin"]
SITE_SOURCES: tuple[SiteSource, ...] = ("boss", "job51", "liepin", "zhaopin")
REQUIRED_LISTING_BUDGET_SOURCES: frozenset[SiteSource] = frozenset({"boss"})
DEFAULT_SOURCE: SiteSource = "boss"
DEFAULT_DETAIL_QUEUE_SOURCE: SiteSource = "liepin"
StandaloneSource: TypeAlias = SiteSource
BOSS_SOURCE: StandaloneSource = "boss"


@dataclass(frozen=True)
class ParsedCompany:
    source_company_id: str
    values: dict[str, Any]


@dataclass(frozen=True)
class ParsedRecruiter:
    source_recruiter_id: str
    values: dict[str, Any]
    active_text: str | None
    is_online: bool | None


@dataclass(frozen=True)
class ParsedJob:
    source_job_id: str
    values: dict[str, Any]
    company: ParsedCompany | None
    recruiter: ParsedRecruiter | None
    relation: tuple[bool, bool] | None
    raw_item: dict[str, Any]
    platform_rank: int | None = None
    is_promoted: bool = False
    anomalies: tuple[str, ...] = ()


@dataclass(frozen=True)
class ParsedItemFailure:
    position: int
    reason: str
    raw_item: Any


@dataclass(frozen=True)
class ParsedCapture:
    items: list[ParsedJob | ParsedItemFailure]
    has_more: bool | None = None
    res_count: int | None = None
    total_count: int | None = None
    platform_lid: str | None = None

    @property
    def jobs(self) -> list[ParsedJob]:
        return [item for item in self.items if isinstance(item, ParsedJob)]

    @property
    def failures(self) -> list[ParsedItemFailure]:
        return [item for item in self.items if isinstance(item, ParsedItemFailure)]
