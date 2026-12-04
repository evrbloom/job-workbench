"""Closed V2 selection and immutable plan payloads, shared by preview and execution."""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, field_validator, model_validator

from app.schemas import ApiModel
from app.sources.types import SearchSource

Source = SearchSource
Priority = Literal["p0", "p1", "p2", "spare"]
Scope = Literal["regular", "full"]
Params = dict[str, str | tuple[str, ...]]


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


class PlanModel(ApiModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ItemsDepth(PlanModel):
    kind: Literal["items"] = "items"
    items: int = Field(gt=0, strict=True)


class UnboundedDepth(PlanModel):
    kind: Literal["unbounded"] = "unbounded"


Depth = Annotated[ItemsDepth | UnboundedDepth, Field(discriminator="kind")]


def depth(value: int | None) -> ItemsDepth | UnboundedDepth:
    if value is not None and (type(value) is not int or value < 0):
        raise ValueError("depth must be a non-negative integer or None")
    return ItemsDepth(items=value) if value else UnboundedDepth()


def join_depth(values: tuple[Depth, ...]) -> Depth:
    if not values:
        raise ValueError("cannot join empty depth requirements")
    if any(value.kind == "unbounded" for value in values):
        return UnboundedDepth()
    return ItemsDepth(items=max(value.items for value in values if value.kind == "items"))


class Selection(PlanModel):
    source: Source
    cities: tuple[str, ...] = Field(min_length=1)
    directions: tuple[str, ...] = Field(min_length=1, max_length=3)
    preset: Literal["daily", "weekly"]

    @field_validator("cities", "directions")
    @classmethod
    def unique_nonempty(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) != len(set(value)) or any(not item or item != item.strip() for item in value):
            raise ValueError("selection must contain unique nonempty keys")
        return value


class SearchIdentity(PlanModel):
    v: Literal[2] = 2
    source: Source
    search_page: str = Field(min_length=1)
    city_key: str = Field(min_length=1)
    city_code: str = Field(min_length=1)
    query: str = Field(min_length=1, max_length=100)
    filters: Params
    sort: str = Field(min_length=1)
    static_params: Params

    @property
    def key(self) -> str:
        return canonical_json(self.model_dump(mode="json"))


class DirectionRequirement(PlanModel):
    direction: str = Field(min_length=1)
    canonical_term: str = Field(min_length=1, max_length=100)
    priority: Priority
    scope: Scope
    configured_depth: Depth
    requested_depth: Depth
    resolved_depth: Depth
    take_ratio: float = Field(gt=0, le=1, allow_inf_nan=False)

    @model_validator(mode="after")
    def coherent_depths(self) -> DirectionRequirement:
        if self.scope == "full":
            if self.requested_depth.kind != "unbounded" or self.take_ratio != 1:
                raise ValueError("full requires a natural endpoint and ratio 1")
        elif self.configured_depth != self.requested_depth:
            raise ValueError("regular requires its configured depth")
        if self.resolved_depth != self.requested_depth:
            raise ValueError("plan-time resolution must not fix an observed ratio target")
        return self


class PlanTask(PlanModel):
    identity: SearchIdentity
    direction_requirements: tuple[DirectionRequirement, ...] = Field(min_length=1)
    target: Depth
    segment_limit: int | None = Field(ge=1, strict=True)
    order_path: tuple[int, ...] = Field(min_length=2)
    split_path: tuple[str, ...] = ()
    url: str = Field(min_length=1)

    @model_validator(mode="after")
    def coherent_target(self) -> PlanTask:
        keys = [(item.direction, item.canonical_term) for item in self.direction_requirements]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate direction requirement")
        if self.target != join_depth(
            tuple(item.resolved_depth for item in self.direction_requirements)
        ):
            raise ValueError("target must be the join of selected requirements")
        if len({item.scope for item in self.direction_requirements}) != 1:
            raise ValueError("cannot mix collection scopes")
        if any(type(value) is not int or value < 0 for value in self.order_path):
            raise ValueError("order path must contain non-negative integers")
        return self


class SplitOption(PlanModel):
    dimension: Literal["experience"] = "experience"
    param: str
    value: str
    label: str
    refines: bool
    exhaustiveness: Literal["verified", "unproven"] = "unproven"


class ProtocolSnapshot(PlanModel):
    batch_size: int = Field(gt=0, strict=True)
    search_cap: int = Field(ge=0, strict=True)
    listing_mode: Literal["scroll", "next_page"]
    split_mode: Literal["none", "url", "filter_click"]
    split_options: tuple[SplitOption, ...]


class PlanSnapshot(PlanModel):
    source: Source
    preset: Literal["daily", "weekly"]
    scope: Scope
    cities: tuple[str, ...] = Field(min_length=1)
    directions: tuple[str, ...] = Field(min_length=1, max_length=3)
    config_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    planner_version: Literal[2] = 2
    roots: tuple[PlanTask, ...] = Field(min_length=1)
    jd_policy: Literal["none", "recent_only", "recent_with_site_backlog"]
    protocol: ProtocolSnapshot

    @model_validator(mode="after")
    def coherent_roots(self) -> PlanSnapshot:
        expected_scope = "regular" if self.preset == "daily" else "full"
        if self.scope != expected_scope:
            raise ValueError("scope does not match preset")
        if len(self.cities) != len(set(self.cities)) or len(self.directions) != len(
            set(self.directions)
        ):
            raise ValueError("duplicate snapshot selection")
        if len({task.identity.key for task in self.roots}) != len(self.roots):
            raise ValueError("duplicate physical root")
        priorities = {"p0", "p1"} if self.preset == "daily" else {"p0", "p1", "p2", "spare"}
        for task in self.roots:
            if task.identity.source != self.source or task.identity.city_key not in self.cities:
                raise ValueError("root outside selected source/cities")
            if task.segment_limit != (self.protocol.search_cap or None):
                raise ValueError("root limit differs from protocol")
            if any(
                item.direction not in self.directions
                or item.priority not in priorities
                or item.scope != self.scope
                for item in task.direction_requirements
            ):
                raise ValueError("requirement outside selection")
        return self

    @property
    def plan_digest(self) -> str:
        return digest(self.model_dump(mode="json"))

    @property
    def requirements_count(self) -> int:
        return sum(len(task.direction_requirements) for task in self.roots)
