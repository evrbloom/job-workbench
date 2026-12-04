from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    field_serializer,
    field_validator,
    model_validator,
)

from app.sources.config import site_config
from app.sources.types import (
    BOSS_SOURCE,
    DEFAULT_DETAIL_QUEUE_SOURCE,
    DEFAULT_SOURCE,
    SiteSource,
    StandaloneSource,
)


def to_camel(value: str) -> str:
    first, *rest = value.split("_")
    return first + "".join(word.capitalize() for word in rest)


class ApiModel(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        serialize_by_alias=True,
    )


class ListingBudget(ApiModel):
    local_date: str
    cap: int
    # Zero when disabled: cap=0 skips COUNT, used is not collected.
    used: int
    remaining: int | None
    exhausted: bool
    resets_at: str


class StandaloneExecution(ApiModel):
    model_config = {"extra": "forbid", "frozen": True, "populate_by_name": True}
    site: StandaloneSource
    session_id: UUID
    executor_owner_id: UUID
    execution_epoch: int = Field(ge=1, strict=True)
    candidate_policy: Literal["site_standalone_v2", "boss_standalone_v2"]

    @model_validator(mode="after")
    def legacy_site(self):
        if self.candidate_policy == "boss_standalone_v2" and self.site != BOSS_SOURCE:
            raise ValueError("legacy policy is BOSS history only")
        return self


class CaptureInput(ApiModel):
    source: SiteSource
    endpoint_key: Literal["search", "detail", "detail_dom", "status"]
    method: Literal["GET", "POST"]
    path: str = Field(pattern=r"^/", max_length=500)
    sanitized_params: dict[str, str | list[str] | None] = Field(default_factory=dict)
    http_status: int = Field(ge=0, le=999)
    code: int | None = None
    body: dict[str, Any] | list[Any] | None = None
    received_at: datetime
    request_started_at: datetime | None = None
    page_elapsed_ms: int | None = Field(default=None, ge=0)
    page_url: str | None = None
    page_load_id: str = Field(min_length=8, max_length=128)
    seq: int = Field(ge=1)
    blocked: bool = False
    kind: Literal["non_json"] | None = None
    origin: Literal["user", "auto"] = "user"
    detail_trigger: Literal["auto", "manual", "page_load", "unknown"] | None = None
    permit_id: str | None = Field(default=None, min_length=36, max_length=36)
    flow_run_id: int | None = Field(default=None, ge=1)
    task_run_id: int | None = Field(default=None, ge=1)
    execution_epoch: int | None = Field(default=None, ge=1, strict=True)
    task_attempt: int | None = Field(default=None, ge=1, strict=True)
    executor_owner_id: UUID | None = None
    standalone_execution: StandaloneExecution | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def enforce_privacy_shape(self) -> CaptureInput:
        if self.standalone_execution is not None and (
            self.source != self.standalone_execution.site
            or self.origin != "auto"
            or self.endpoint_key not in {"detail", "detail_dom"}
            or any(
                value is not None
                for value in (
                    self.flow_run_id,
                    self.task_run_id,
                    self.execution_epoch,
                    self.task_attempt,
                    self.executor_owner_id,
                )
            )
        ):
            raise ValueError("standalone detail identity cannot be mixed with ordinary execution")
        if self.endpoint_key == "status":
            if self.body is not None or self.sanitized_params or self.page_url is not None:
                raise ValueError("status captures may contain only path/code plus common metadata")
            if self.kind == "non_json" and self.code is not None:
                raise ValueError("non-JSON status captures cannot include a response code")
        elif self.endpoint_key == "detail_dom":
            allowed = {
                "sourceJobId",
                "title",
                "company",
                "salaryText",
                "salaryMin",
                "salaryMax",
                "salaryMonths",
                "city",
                "district",
                "experience",
                "education",
                "tags",
                "description",
                "responsibilities",
                "requirements",
                "companyIndustry",
                "companySize",
                "benefits",
                "canonicalUrl",
            }
            if (
                not isinstance(self.body, dict)
                or self.sanitized_params
                or self.code not in (None, 0)
                or not self.page_url
                or set(self.body) - allowed
            ):
                raise ValueError("detail_dom captures must match the DOM detail field allowlist")
            parsed_page_url = urlsplit(self.page_url)
            hostname = (parsed_page_url.hostname or "").lower()
            config = site_config(self.source)
            matched = (
                re.fullmatch(config.detail_path_pattern, self.path)
                if config.detail_path_pattern
                else None
            )
            valid_host = any(
                hostname == domain or hostname.endswith(f".{domain}") for domain in config.domains
            )
            if (
                matched is None
                or self.body.get("sourceJobId") != matched.group(1)
                or not valid_host
                or parsed_page_url.path != self.path
                or parsed_page_url.query
                or parsed_page_url.fragment
                or (
                    self.body.get("canonicalUrl") is not None
                    and self.body.get("canonicalUrl") != self.page_url
                )
            ):
                raise ValueError("detail_dom sourceJobId must come from the detail page path")
        elif self.body is None or self.page_url is None:
            raise ValueError("search/detail captures require body and pageUrl")
        if self.endpoint_key != "status" and self.kind is not None:
            raise ValueError("kind is only valid for status captures")
        if self.origin == "auto" and self.endpoint_key not in {"detail", "detail_dom", "status"}:
            raise ValueError("only detail/status captures may have an automation origin")
        if (
            self.origin == "auto"
            and self.endpoint_key in {"detail", "detail_dom"}
            and self.permit_id is None
        ):
            raise ValueError("automated detail captures require a risk permit")
        if self.endpoint_key not in {"detail", "detail_dom"} and self.permit_id is not None:
            raise ValueError("only detail captures may carry a risk permit")
        if self.origin == "user" and self.permit_id is not None:
            raise ValueError("manual captures cannot carry a risk permit")
        if self.endpoint_key in {"detail", "detail_dom"}:
            if self.detail_trigger is None:
                self.detail_trigger = "unknown"
            if self.origin == "auto" and self.detail_trigger != "auto":
                raise ValueError("automated detail captures must use the auto trigger")
            if self.origin == "user" and self.detail_trigger == "auto":
                raise ValueError("manual detail captures cannot use the auto trigger")
        elif self.detail_trigger is not None or self.request_started_at is not None:
            raise ValueError("detail trigger metadata is only valid for detail captures")
        return self


class CaptureBatchRequest(ApiModel):
    captures: list[CaptureInput] = Field(min_length=1, max_length=100)


class CaptureItemResult(ApiModel):
    page_load_id: str
    seq: int
    endpoint_key: str
    status: Literal["parsed", "partial", "failed", "duplicate", "skipped"]
    job_count: int = 0
    jobs_created: int = 0
    jobs_updated: int = 0
    jd_completed: int = 0


class CaptureBatchResult(ApiModel):
    received: int
    stored: int
    duplicates: int
    parsed: int
    partial: int
    failed: int
    jobs_created: int
    jobs_updated: int
    items: list[CaptureItemResult]


class JobInput(ApiModel):
    source: SiteSource
    source_job_id: str | None = None
    url: HttpUrl
    title: str = Field(min_length=1, max_length=255)
    company: str = Field(min_length=1, max_length=255)
    salary_text: str | None = None
    salary_min: float | None = Field(default=None, ge=0)
    salary_max: float | None = Field(default=None, ge=0)
    salary_months: int | None = Field(default=None, ge=1, le=24)
    city: str | None = None
    district: str | None = None
    address: str | None = None
    experience: str | None = None
    education: str | None = None
    tags: list[str] = Field(default_factory=list)
    recruiter_name: str | None = None
    captured_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    description: str | None = None
    responsibilities: str | None = None
    requirements: str | None = None
    company_industry: str | None = None
    company_size: str | None = None
    benefits: list[str] = Field(default_factory=list)

    @field_validator("tags", "benefits")
    @classmethod
    def normalize_string_lists(cls, values: list[str]) -> list[str]:
        normalized = [
            unicodedata.normalize("NFKC", value).strip()
            for value in values
            if value and value.strip()
        ]
        return list(dict.fromkeys(normalized))


class JobBatchRequest(ApiModel):
    jobs: list[JobInput] = Field(min_length=1, max_length=200)


class JobBatchResult(ApiModel):
    received: int
    created: int
    updated: int
    unchanged: int
    total: int


class DetailStatusRequest(ApiModel):
    source: SiteSource = DEFAULT_SOURCE
    job_ids: list[str] = Field(min_length=1, max_length=500)


class DetailStatusResult(ApiModel):
    missing: list[str]
    present: list[str]
    flags: dict[str, list[str]] = Field(default_factory=dict)


class PageJobRead(ApiModel):
    source_job_id: str
    title: str
    company: str
    salary_text: str | None
    experience: str | None
    canonical_url: str
    has_jd: bool
    p0: bool
    has_ai_signal: bool
    exclude_flags: list[str]
    is_agency: bool


class PageJobsResult(ApiModel):
    source: SiteSource
    page_load_id: str
    term: str | None
    items: list[PageJobRead]


class JdPendingItem(ApiModel):
    id: int
    source_job_id: str
    title: str
    company: str
    city: str | None
    canonical_url: str
    matched_terms: list[str]
    reason: Literal["missing", "stale", "summary_changed"]
    queue_scope: Literal["daily", "backlog"]
    core_term: bool
    new_this_week: bool
    priority_tier: Literal["p0", "p1", "p2", "p3", "spare", "unknown"]
    priority_score: float | None = None
    priority_reasons: dict[str, Any]
    exclude_flags: list[str]
    flag_evidence: dict[str, list[dict[str, str]]]


class JdPendingResult(ApiModel):
    source: SiteSource
    terms: list[str]
    total: int
    pending: int
    related_pending: int
    daily_pending: int
    backlog_pending: int
    unavailable: int
    with_jd: int
    items: list[JdPendingItem]


class CoverageSliceRead(ApiModel):
    filters: dict[str, Any]
    label: str | None
    status: str
    res_count: int | None
    unique_jobs: int
    truncated: bool


class TermCoverageRead(ApiModel):
    source: SiteSource
    term: str
    city_code: str | None
    platform_total: int | None
    unique_jobs: int
    with_jd: int
    coverage: float | None
    needs_split: bool
    complete: bool
    slices: list[CoverageSliceRead]
    experience_done: list[str]
    experience_remaining: list[str]
    truncated_slices: list[str]


class RiskStateRead(ApiModel):
    execution_claim: dict[str, Any] | None = None
    effective_request_load: dict[str, int] | None = None
    listing_budget: ListingBudget
    source: SiteSource
    level: int = Field(
        ge=0,
        le=3,
        description="最近一次有效风控事件的等级；是否仍锁定请以 lockedUntil 为准。",
    )
    locked_until: datetime | None
    listing_locked_until: datetime | None
    listing_lock_reason: str | None
    confirmation_required: bool = False
    pending_event_id: int | None = None
    cap_multiplier: float
    daily_cap: int
    hourly_cap: int
    today_used: int
    hour_used: int
    today_reserved: int
    hour_reserved: int
    clean_streak: int
    detail_rate_policy: str = "none"
    min_interval_seconds: int = 0
    total_daily_cap: int = 0
    total_today_used: int = 0
    adaptive_rate: bool = False
    hourly_max: int | None = None
    rate_changed_at: datetime | None = None
    next_ramp_at: datetime | None = None
    ceiling_rate: int | None = None
    ceiling_until: datetime | None = None

    @field_serializer(
        "locked_until", "listing_locked_until", "rate_changed_at", "next_ramp_at", "ceiling_until"
    )
    def serialize_lock_time(self, value: datetime | None) -> str | None:
        return (
            (value.replace(tzinfo=UTC) if value.tzinfo is None else value).astimezone().isoformat()
            if value is not None
            else None
        )


class RiskEventInput(ApiModel):
    source: SiteSource = DEFAULT_SOURCE
    kind: Literal["verification", "rate_limit", "forced_logout"]
    detail: dict[str, Any] = Field(default_factory=dict)


class RiskEventResultRead(ApiModel):
    id: int
    created: bool
    level: int
    state: RiskStateRead


class RiskEventRead(ApiModel):
    id: int
    source: SiteSource
    kind: str
    level: int
    origin: str
    occurred_at: datetime
    classification: Literal["pending", "confirmed_risk", "benign"]
    classified_at: datetime | None = None
    user_note: str | None = None
    code: int | None = None
    path: str | None = None

    @field_serializer("occurred_at", "classified_at")
    def serialize_event_time(self, value: datetime | None) -> str | None:
        return (
            (value.replace(tzinfo=UTC) if value.tzinfo is None else value).astimezone().isoformat()
            if value is not None
            else None
        )


class RiskClassificationInput(ApiModel):
    classification: Literal["confirmed_risk", "benign"]
    note: str | None = Field(default=None, max_length=500)


class RiskPermitInput(ApiModel):
    source: SiteSource = DEFAULT_SOURCE
    owner_id: str = Field(min_length=8, max_length=128)
    flow_run_id: int | None = Field(default=None, ge=1)
    task_run_id: int | None = Field(default=None, ge=1)
    execution_epoch: int | None = Field(default=None, ge=1, strict=True)
    task_attempt: int | None = Field(default=None, ge=1, strict=True)
    executor_owner_id: UUID | None = None
    standalone_execution: StandaloneExecution | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    source_job_id: str | None = Field(default=None, min_length=1, max_length=128)
    detail_url: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def execution_shape(self):
        if self.standalone_execution is not None:
            if (
                self.source != self.standalone_execution.site
                or not self.source_job_id
                or not self.detail_url
                or any(
                    v is not None
                    for v in (
                        self.flow_run_id,
                        self.task_run_id,
                        self.execution_epoch,
                        self.task_attempt,
                        self.executor_owner_id,
                    )
                )
            ):
                raise ValueError("standalone permit requires one identity and target")
        elif self.source_job_id is not None or self.detail_url is not None:
            raise ValueError("standalone target requires identity")
        return self


class RiskPermitRead(ApiModel):
    allowed: bool
    reason: str | None
    permit_id: str | None
    retry_at: datetime | None
    state: RiskStateRead

    @field_serializer("retry_at")
    def serialize_retry_at(self, value: datetime | None) -> str | None:
        return (
            (value.replace(tzinfo=UTC) if value.tzinfo is None else value).astimezone().isoformat()
            if value is not None
            else None
        )


class HourlyLimitInput(ApiModel):
    source: SiteSource = DEFAULT_DETAIL_QUEUE_SOURCE
    hourly_max: int = Field(ge=10, le=120)


class ListingActionDiagnosticInput(ApiModel):
    model_config = ConfigDict(extra="forbid")
    stage: Literal["dom", "capture_flush", "listing_admission", "gate", "transport"]
    code: Literal[
        "profile_missing",
        "listing_unrecognized",
        "no_next_button",
        "action_aborted",
        "capture_not_persisted",
        "risk_confirmation",
        "risk_locked",
        "listing_daily_cap",
        "listing_budget_unavailable",
        "listing_binding_required",
        "stale_execution",
        "page_load_mismatch",
        "execution_busy",
        "admission_conflict",
        "action_wait",
        "action_loop",
        "navigation_budget",
        "backend_unavailable",
        "http_error",
        "storage_error",
        "feedback_failed",
        "unknown_failure",
        "ready_no_cards",
        "advance_capture_timeout",
    ]
    action_kind: (
        Literal["navigate", "click_next", "click_card", "click_filter", "scroll"] | None
    ) = None
    http_status: int | None = Field(default=None, ge=100, le=599, strict=True)
    wait_ms: int | None = Field(default=None, ge=0, le=86_400_000, strict=True)
    elapsed_ms: int | None = Field(default=None, ge=0, le=86_400_000, strict=True)
    queue_remaining: int | None = Field(default=None, ge=0, le=500, strict=True)


class AutomationActivityInput(ApiModel):
    diagnostic: ListingActionDiagnosticInput | None = None
    flow_run_id: int | None = Field(default=None, ge=1, strict=True)
    task_run_id: int | None = Field(default=None, ge=1, strict=True)
    execution_epoch: int | None = Field(default=None, ge=1, strict=True)
    task_attempt: int | None = Field(default=None, ge=1, strict=True)
    event_seq: int | None = Field(default=None, ge=0, strict=True)
    executor_owner_id: UUID | None = None
    source: SiteSource
    action: Literal["started", "advanced", "stopped"]
    page_load_id: str = Field(min_length=8, max_length=128)
    page: int | None = Field(default=None, ge=1)
    captured: int = Field(default=0, ge=0)
    reason: str | None = Field(default=None, max_length=64)


class DetailFailureInput(ApiModel):
    source: SiteSource
    kind: Literal["detail_not_found", "job_closed"]
    path: str = Field(pattern=r"^/", max_length=500)
    permit_id: str | None = Field(default=None, max_length=36)
    lifecycle_status: Literal["paused", "closed"] | None = None
    note: str | None = Field(default=None, max_length=50)

    @model_validator(mode="after")
    def validate_lifecycle_signal(self) -> DetailFailureInput:
        config = site_config(self.source)
        if config.jd_strategy != "detail_queue" or not re.fullmatch(
            config.detail_path_pattern, self.path
        ):
            raise ValueError("source does not support detail queue failures")
        if self.kind == "job_closed" and (self.lifecycle_status is None or self.note is None):
            raise ValueError("job_closed requires lifecycleStatus and note")
        if self.kind == "detail_not_found" and (
            self.lifecycle_status is not None or self.note is not None
        ):
            raise ValueError("detail_not_found cannot include lifecycle fields")
        return self


class DetailFailureRead(ApiModel):
    anomaly_id: int
    permit_cancelled: bool
    lifecycle_status: str | None = None
    failure_count: int = 0
    retry_at: datetime | None = None


class AutomationActivityRead(ApiModel):
    id: int
    recorded: bool


class TodayActivityRead(ApiModel):
    source: SiteSource
    list_batches: int
    jobs_created: int
    jobs_updated: int
    jd_manual: int
    jd_auto: int
    last_ingested_at: datetime | None
    last_failure: str | None

    @field_serializer("last_ingested_at")
    def serialize_last_ingested_at(self, value: datetime | None) -> str | None:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone().isoformat()


class JobChangeDetailRead(ApiModel):
    field: str
    old_value: Any = None
    new_value: Any = None
    old_length: int | None = None
    new_length: int | None = None
    similarity: float | None = None
    truncated: bool = False


class JobChangeRead(ApiModel):
    id: str
    job_id: int
    source: str
    source_job_id: str | None
    title: str
    company: str
    canonical_url: str
    level: Literal["important", "general"]
    source_event: Literal["snapshot", "lifecycle", "refresh"]
    changed_at: datetime
    changes: list[JobChangeDetailRead]

    @field_serializer("changed_at")
    def serialize_changed_at(self, value: datetime) -> str:
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone().isoformat()


class JobChangeList(ApiModel):
    items: list[JobChangeRead]
    total: int


class MatchReasonRead(ApiModel):
    code: str
    message: str
    terms: list[str]
    field: str
    section: str | None = None
    paragraph_index: int | None = None


class JobRead(ApiModel):
    id: int
    source: str
    source_job_id: str | None
    canonical_url: str
    title: str
    company: str
    salary_text: str | None
    salary_min: float | None
    salary_max: float | None
    salary_months: int | None
    city: str | None
    district: str | None
    address: str | None
    experience: str | None
    education: str | None
    tags: list[str]
    recruiter_name: str | None
    description: str | None
    responsibilities: str | None
    requirements: str | None
    company_industry: str | None
    company_size: str | None
    benefits: list[str]
    first_seen_at: datetime
    last_seen_at: datetime
    capture_count: int
    status: str
    first_seen_week: str | None
    last_seen_week: str | None
    seen_weeks: int
    missing_weeks: int
    lifecycle_status: str
    repost_of_job_id: int | None
    salary_change_count: int
    jd_change_count: int
    repost_count: int
    exclude_flags: list[str] = Field(validation_alias="exclude_flags_json")
    flag_evidence: dict[str, list[dict[str, str]]] = Field(validation_alias="flag_evidence_json")
    match_band: Literal["H", "M", "boundary", "L", "excluded"] | None
    match_direction: str | None
    match_score: int | None
    match_reasons: list[MatchReasonRead] | None = Field(validation_alias="match_reasons_json")
    match_rule_version: str | None

    model_config = ConfigDict(
        from_attributes=True, alias_generator=to_camel, serialize_by_alias=True
    )

    @field_serializer("first_seen_at", "last_seen_at")
    def serialize_local_datetime(self, value: datetime) -> str:
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone().isoformat()


class JobList(ApiModel):
    items: list[JobRead]
    total: int
    offset: int
    limit: int
