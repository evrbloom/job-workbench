from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.sources.execution_policy import STANDALONE_CLAIM_KIND_CHECK


def utc_now() -> datetime:
    return datetime.now(UTC)


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("source", "source_job_id", name="uq_jobs_source_job_id"),
        UniqueConstraint("source", "canonical_url", name="uq_jobs_source_canonical_url"),
        Index("ix_jobs_source_fingerprint", "source", "fingerprint"),
        Index("ix_jobs_source_first_seen", "source", "first_seen_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    source_job_id: Mapped[str | None] = mapped_column(String(255))
    canonical_url: Mapped[str] = mapped_column(Text, nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)

    title: Mapped[str] = mapped_column(String(255), nullable=False)
    company: Mapped[str] = mapped_column(String(255), nullable=False)
    salary_text: Mapped[str | None] = mapped_column(String(100))
    salary_min: Mapped[float | None] = mapped_column(Float)
    salary_max: Mapped[float | None] = mapped_column(Float)
    salary_months: Mapped[int | None] = mapped_column(Integer)
    city: Mapped[str | None] = mapped_column(String(100))
    district: Mapped[str | None] = mapped_column(String(100))
    address: Mapped[str | None] = mapped_column(Text)
    experience: Mapped[str | None] = mapped_column(String(100))
    education: Mapped[str | None] = mapped_column(String(100))
    tags: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    recruiter_name: Mapped[str | None] = mapped_column(String(100))
    description: Mapped[str | None] = mapped_column(Text)
    responsibilities: Mapped[str | None] = mapped_column(Text)
    requirements: Mapped[str | None] = mapped_column(Text)
    company_industry: Mapped[str | None] = mapped_column(String(100))
    company_size: Mapped[str | None] = mapped_column(String(100))
    benefits: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)

    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id"), index=True)
    recruiter_id: Mapped[int | None] = mapped_column(ForeignKey("recruiters.id"), index=True)
    city_code: Mapped[str | None] = mapped_column(String(32))
    business_area: Mapped[str | None] = mapped_column(String(100))
    lat: Mapped[float | None] = mapped_column(Float)
    lng: Mapped[float | None] = mapped_column(Float)
    job_type: Mapped[str | None] = mapped_column(String(50))
    platform_category: Mapped[str | None] = mapped_column(String(100))
    headcount: Mapped[int | None] = mapped_column(Integer)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    skills_json: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    capture_method: Mapped[str] = mapped_column(String(16), default="dom", nullable=False)
    detail_fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    auto_jd_excluded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    parser_version: Mapped[str | None] = mapped_column(String(32))
    relevance: Mapped[str | None] = mapped_column(String(16))
    subtype: Mapped[str | None] = mapped_column(String(50))
    exclude_flags_json: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    flag_evidence_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    is_agency: Mapped[bool | None] = mapped_column(Boolean)
    anonymous_code: Mapped[int | None] = mapped_column(Integer)
    rule_version: Mapped[str | None] = mapped_column(String(32))
    match_band: Mapped[str | None] = mapped_column(String(16), index=True)
    match_direction: Mapped[str | None] = mapped_column(String(32))
    match_score: Mapped[int | None] = mapped_column(Integer)
    match_reasons_json: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)
    match_rule_version: Mapped[str | None] = mapped_column(String(32))
    match_scored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    job_valid_status: Mapped[int | None] = mapped_column(Integer)
    invalid_status: Mapped[bool | None] = mapped_column(Boolean)
    job_status_desc: Mapped[str | None] = mapped_column(String(100))
    # Deprecated, retained for database compatibility; no reader uses this legacy counter.
    seen_days: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    seen_run_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    missing_streak: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    lifecycle_status: Mapped[str] = mapped_column(String(32), default="active", nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lifecycle_evidence: Mapped[str | None] = mapped_column(String(32))
    lifecycle_note: Mapped[str | None] = mapped_column(String(50))
    repost_of_job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id"))
    first_seen_week: Mapped[str | None] = mapped_column(String(10), index=True)
    last_seen_week: Mapped[str | None] = mapped_column(String(10), index=True)
    seen_weeks: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    missing_weeks: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    lifecycle_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    salary_change_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    jd_change_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    repost_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    capture_count: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="active", nullable=False)

    snapshots: Mapped[list[JobSnapshot]] = relationship(
        back_populates="job", cascade="all, delete-orphan"
    )


class JobSnapshot(Base):
    __tablename__ = "job_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    captured_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    salary_text: Mapped[str | None] = mapped_column(String(100))
    description_hash: Mapped[str | None] = mapped_column(String(64))
    recruiter_name: Mapped[str | None] = mapped_column(String(100))
    raw_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    changed_fields: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    old_values_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    new_values_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    salary_min: Mapped[float | None] = mapped_column(Float)
    salary_max: Mapped[float | None] = mapped_column(Float)
    recruiter_id: Mapped[int | None] = mapped_column(ForeignKey("recruiters.id"))
    parser_version: Mapped[str | None] = mapped_column(String(32))

    job: Mapped[Job] = relationship(back_populates="snapshots")


class JobRefreshEvent(Base):
    __tablename__ = "job_refresh_events"
    __table_args__ = (
        UniqueConstraint(
            "job_id",
            "observed_at",
            "posted_at",
            name="uq_job_refresh_events_observation",
        ),
        Index("ix_job_refresh_events_source_observed", "source", "observed_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(
        ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    posted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)


class SchemaVersion(Base):
    __tablename__ = "schema_version"

    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    # Deprecated metadata column; retained without migration or data deletion.
    applied_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class RawResponse(Base):
    __tablename__ = "raw_responses"
    __table_args__ = (
        UniqueConstraint("content_hash", name="uq_raw_responses_content_hash"),
        Index("ix_raw_responses_source_path_received_at", "source", "url_path", "received_at"),
        Index("ix_raw_responses_endpoint_received_source", "endpoint_key", "received_at", "source"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    endpoint_key: Mapped[str] = mapped_column(String(50), nullable=False)
    url_path: Mapped[str] = mapped_column(Text, nullable=False)
    params_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    http_status: Mapped[int] = mapped_column(Integer, nullable=False)
    body_gz: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    page_url: Mapped[str | None] = mapped_column(Text)
    page_load_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    parser_version: Mapped[str | None] = mapped_column(String(32))
    parse_status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    parse_error: Mapped[str | None] = mapped_column(Text)


class Topic(Base):
    """Deprecated schema anchor for legacy search_terms/search_queries migrations."""

    __tablename__ = "topics"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(8), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    priority: Mapped[int] = mapped_column(Integer, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class SearchTerm(Base):
    """Deprecated schema anchor retained because SearchRun still has a legacy query FK."""

    __tablename__ = "search_terms"
    __table_args__ = (UniqueConstraint("topic_id", "term", name="uq_search_terms_topic_term"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    topic_id: Mapped[int] = mapped_column(ForeignKey("topics.id"), nullable=False, index=True)
    term: Mapped[str] = mapped_column(String(100), nullable=False)
    origin: Mapped[str] = mapped_column(String(16), default="seed", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    # Deprecated legacy vocabulary field; retained without migration or data deletion.
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class SearchQuery(Base):
    """Deprecated schema anchor retained for SearchRun.query_id and migration replay."""

    __tablename__ = "search_queries"
    __table_args__ = (
        UniqueConstraint(
            "term_id", "source", "city_code", "filters_key", name="uq_search_queries_natural"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Deprecated legacy query linkage; the active plan comes from profile.toml.
    term_id: Mapped[int] = mapped_column(ForeignKey("search_terms.id"), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    city_code: Mapped[str] = mapped_column(String(32), nullable=False)
    filters_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    filters_key: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    # Deprecated legacy scheduling fields; Flow/Task ordering is authoritative.
    routine: Mapped[str] = mapped_column(String(16), default="daily", nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class SearchRun(Base):
    __tablename__ = "search_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_run_id: Mapped[int | None] = mapped_column(ForeignKey("task_runs.id"), index=True)
    query_id: Mapped[int | None] = mapped_column(ForeignKey("search_queries.id"), index=True)
    execution_epoch: Mapped[int | None] = mapped_column(Integer)
    task_attempt: Mapped[int | None] = mapped_column(Integer)
    page_load_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    term: Mapped[str | None] = mapped_column(String(100))
    city_code: Mapped[str | None] = mapped_column(String(32))
    filters_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    run_type: Mapped[str] = mapped_column(String(16), default="adhoc", nullable=False)
    routine_date: Mapped[str | None] = mapped_column(String(10))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default="running", nullable=False)
    stop_reason: Mapped[str | None] = mapped_column(String(32))
    batch_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    raw_item_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    unique_job_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    new_job_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_rank: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    res_count: Mapped[int | None] = mapped_column(Integer)
    total_count: Mapped[int | None] = mapped_column(Integer)
    platform_lid: Mapped[str | None] = mapped_column(String(255))
    truncated: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class FlowRun(Base):
    __tablename__ = "flow_runs"
    __table_args__ = (
        Index(
            "uq_flow_runs_start_request",
            "start_request_id",
            unique=True,
            sqlite_where=text("start_request_id IS NOT NULL"),
        ),
        Index(
            "uq_flow_runs_site_open",
            "site",
            unique=True,
            sqlite_where=text("status IN ('pending','running','waiting','paused','blocked')"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    flow: Mapped[str] = mapped_column(String(64), nullable=False)
    site: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    start_request_id: Mapped[str | None] = mapped_column(String(36))
    start_request_hash: Mapped[str | None] = mapped_column(String(64))
    execution_epoch: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    executor_owner_id: Mapped[str | None] = mapped_column(String(64))
    trigger: Mapped[str] = mapped_column(String(16), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    local_date: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    current_task_run_id: Mapped[int | None] = mapped_column(Integer)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stop_reason: Mapped[str | None] = mapped_column(String(32))
    stats_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )


class TaskRun(Base):
    __tablename__ = "task_runs"
    __table_args__ = (
        UniqueConstraint("flow_run_id", "kind", "term", "filters_key", name="uq_task_runs_natural"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    flow_run_id: Mapped[int] = mapped_column(
        ForeignKey("flow_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    site: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    term: Mapped[str | None] = mapped_column(String(100))
    filters_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    filters_key: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    pages: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    jobs: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    new_jobs: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    jd_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    stop_reason: Mapped[str | None] = mapped_column(String(32))
    checkpoint_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )


class ResultBatch(Base):
    __tablename__ = "result_batches"
    __table_args__ = (UniqueConstraint("run_id", "seq", name="uq_result_batches_run_seq"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("search_runs.id"), nullable=False, index=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    raw_response_id: Mapped[int] = mapped_column(ForeignKey("raw_responses.id"), nullable=False)
    item_count: Mapped[int] = mapped_column(Integer, nullable=False)
    has_more: Mapped[bool] = mapped_column(Boolean, nullable=False)
    res_count: Mapped[int | None] = mapped_column(Integer)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class SearchObservation(Base):
    __tablename__ = "search_observations"
    __table_args__ = (
        UniqueConstraint("batch_id", "pos_in_batch", name="uq_observations_batch_position"),
        Index("ix_search_observations_seen_run_job", "seen_at", "run_id", "job_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("search_runs.id"), nullable=False, index=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("result_batches.id"), nullable=False)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id"), nullable=False, index=True)
    rank_abs: Mapped[int] = mapped_column(Integer, nullable=False)
    platform_rank: Mapped[int | None] = mapped_column(Integer)
    batch_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    pos_in_batch: Mapped[int] = mapped_column(Integer, nullable=False)
    dup_in_run: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_promoted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    flags_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class JobLifecycleEvent(Base):
    __tablename__ = "job_lifecycle_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(
        ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    from_status: Mapped[str] = mapped_column(String(32), nullable=False)
    to_status: Mapped[str] = mapped_column(String(32), nullable=False)
    evidence: Mapped[str] = mapped_column(String(32), nullable=False)
    note: Mapped[str | None] = mapped_column(String(50))
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False, index=True
    )


class CaptureAnomaly(Base):
    __tablename__ = "capture_anomalies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    kind: Mapped[str] = mapped_column(String(50), nullable=False)
    run_id: Mapped[int | None] = mapped_column(ForeignKey("search_runs.id"), index=True)
    url: Mapped[str | None] = mapped_column(Text)
    detail: Mapped[str | None] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class InteractionEvent(Base):
    __tablename__ = "interaction_events"
    __table_args__ = (
        Index(
            "ix_interaction_events_source_type_origin_occurred",
            "source",
            "event_type",
            "origin",
            "occurred_at",
        ),
        CheckConstraint("origin IN ('user', 'auto')", name="ck_interaction_events_origin"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id"), index=True)
    recruiter_id: Mapped[int | None] = mapped_column(ForeignKey("recruiters.id"), index=True)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id"), index=True)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    origin: Mapped[str] = mapped_column(String(16), nullable=False)
    # How a detail request was triggered. Nullable only while migrations 1-18
    # are replayed; migration 019 backfills every existing row conservatively.
    detail_trigger: Mapped[str | None] = mapped_column(String(16))
    endpoint_key: Mapped[str | None] = mapped_column(String(50))
    page_load_id: Mapped[str | None] = mapped_column(String(128), index=True)
    risk_permit_id: Mapped[str | None] = mapped_column(ForeignKey("risk_permits.id"))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class RiskEvent(Base):
    __tablename__ = "risk_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    level: Mapped[int] = mapped_column(Integer, nullable=False)
    origin: Mapped[str] = mapped_column(String(32), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False, index=True
    )
    detail_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    context_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    # Nullable for databases while migrations 1-16 are being replayed; migration
    # 017 backfills every existing row and all new writers set it explicitly.
    classification: Mapped[str | None] = mapped_column(String(20), default="pending")
    classified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    user_note: Mapped[str | None] = mapped_column(Text)


class RiskPermit(Base):
    __tablename__ = "risk_permits"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    owner_id: Mapped[str] = mapped_column(String(128), nullable=False)
    reserved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    execution_claim_id: Mapped[str | None] = mapped_column(
        ForeignKey("site_execution_claims.claim_id")
    )
    execution_epoch: Mapped[int | None] = mapped_column(Integer)
    executor_owner_id: Mapped[str | None] = mapped_column(String(36))
    candidate_policy: Mapped[str | None] = mapped_column(String(40))
    source_job_id: Mapped[str | None] = mapped_column(String(128))
    detail_path: Mapped[str | None] = mapped_column(Text)
    navigation_authorized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SiteExecutionClaim(Base):
    """Execution ownership only; ordinary Flow/Task checkpoints stay authoritative."""

    __tablename__ = "site_execution_claims"
    __table_args__ = (
        UniqueConstraint("claim_id"),
        CheckConstraint("execution_epoch >= 1", name="ck_execution_claim_epoch"),
        CheckConstraint(STANDALONE_CLAIM_KIND_CHECK, name="ck_execution_claim_kind"),
        Index(
            "uq_execution_claim_site_open",
            "site",
            unique=True,
            sqlite_where=text(
                "status IN ('flow_pending','jd_starting','jd_running','jd_waiting','revoking')"
            ),
        ),
        Index(
            "uq_execution_claim_flow_request",
            "flow_request_id",
            unique=True,
            sqlite_where=text("flow_request_id IS NOT NULL"),
        ),
        Index("ix_execution_claim_site_created", "site", "created_at", "id"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    claim_id: Mapped[str] = mapped_column(String(36), nullable=False)
    site: Mapped[str] = mapped_column(String(32), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    executor_owner_id: Mapped[str] = mapped_column(String(36), nullable=False)
    execution_epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    candidate_policy: Mapped[str | None] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    stop_reason: Mapped[str | None] = mapped_column(String(64))
    flow_request_id: Mapped[str | None] = mapped_column(String(36))
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expected_flow_run_id: Mapped[int | None] = mapped_column(Integer)
    expected_flow_epoch: Mapped[int | None] = mapped_column(Integer)
    confirmed_flow_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("flow_runs.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AutomationSetting(Base):
    __tablename__ = "automation_settings"

    source: Mapped[str] = mapped_column(String(32), primary_key=True)
    sprint_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    sprint_daily_cap: Mapped[int] = mapped_column(Integer, nullable=False)
    hourly_max: Mapped[int | None] = mapped_column(Integer)
    hourly_current: Mapped[int | None] = mapped_column(Integer)
    rate_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ceiling_rate: Mapped[int | None] = mapped_column(Integer)
    ceiling_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Deprecated legacy per-site switch; the common Flow and site policy are authoritative.
    detail_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    detail_daily_stage: Mapped[int] = mapped_column(Integer, default=50, nullable=False)
    detail_stage_date: Mapped[str | None] = mapped_column(String(10))
    # Deprecated timestamp paired with detail_enabled; retained for compatibility.
    detail_enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )


class Annotation(Base):
    __tablename__ = "annotations"
    __table_args__ = (
        UniqueConstraint("job_id", "namespace", "key", name="uq_annotations_job_namespace_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(
        ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    namespace: Mapped[str] = mapped_column(String(64), nullable=False)
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    value_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )


class Company(Base):
    __tablename__ = "companies"
    __table_args__ = (
        UniqueConstraint("source", "source_company_id", name="uq_companies_source_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    source_company_id: Mapped[str] = mapped_column(String(255), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    brand_name: Mapped[str | None] = mapped_column(String(255))
    industry: Mapped[str | None] = mapped_column(String(100))
    size_text: Mapped[str | None] = mapped_column(String(100))
    size_min: Mapped[int | None] = mapped_column(Integer)
    stage: Mapped[str | None] = mapped_column(String(100))
    is_hidden_name: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    tier: Mapped[str] = mapped_column(String(16), default="unknown", nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class Recruiter(Base):
    __tablename__ = "recruiters"
    __table_args__ = (
        UniqueConstraint("source", "source_recruiter_id", name="uq_recruiters_source_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    source_recruiter_id: Mapped[str] = mapped_column(String(255), nullable=False)
    name: Mapped[str | None] = mapped_column(String(100))
    title: Mapped[str | None] = mapped_column(String(100))
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id"), index=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class RecruiterActivity(Base):
    __tablename__ = "recruiter_activity"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    recruiter_id: Mapped[int] = mapped_column(ForeignKey("recruiters.id"), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    active_text: Mapped[str | None] = mapped_column(String(100))
    is_online: Mapped[bool | None] = mapped_column(Boolean)


class JobRelationFlag(Base):
    __tablename__ = "job_relation_flags"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id"), nullable=False, index=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    interested: Mapped[bool] = mapped_column(Boolean, nullable=False)
    already_applied: Mapped[bool] = mapped_column(Boolean, nullable=False)
