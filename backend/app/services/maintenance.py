from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event, func, inspect, select
from sqlalchemy.orm import Session

from app.db import default_database_path
from app.models.job import Job, JobRefreshEvent, JobSnapshot, RawResponse, SearchObservation
from app.services.stale_window import stale_window_status
from app.sources.config import site_config
from app.sources.types import SITE_SOURCES

LIFECYCLE_STATUSES = ("active", "paused", "suspected_closed", "closed")


def _enabled_sources() -> list[str]:
    return [source for source in SITE_SOURCES if site_config(source).enabled]


def configured_database_path() -> Path:
    configured = os.getenv("JOB_HUNTER_DB_PATH")
    return Path(configured).expanduser() if configured else default_database_path()


def create_read_only_engine(path: Path) -> Engine:
    resolved = path.resolve()

    def connect() -> sqlite3.Connection:
        return sqlite3.connect(
            f"file:{resolved}?mode=ro",
            uri=True,
            check_same_thread=False,
        )

    engine = create_engine(
        "sqlite://",
        creator=connect,
        json_serializer=lambda value: json.dumps(value, ensure_ascii=False),
        json_deserializer=json.loads,
    )

    @event.listens_for(engine, "connect")
    def enforce_read_only(dbapi_connection, _connection_record) -> None:  # type: ignore[no-untyped-def]
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA query_only=ON")
        cursor.close()

    return engine


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _database_path(session: Session) -> Path | None:
    bind = session.get_bind()
    database = bind.url.database if bind is not None else None
    return Path(database) if database and database != ":memory:" else None


def _table_counts(session: Session) -> dict[str, int]:
    connection = session.connection()
    counts: dict[str, int] = {}
    for table in sorted(inspect(connection).get_table_names()):
        quoted = table.replace('"', '""')
        counts[table] = int(
            connection.exec_driver_sql(f'SELECT COUNT(*) FROM "{quoted}"').scalar_one()
        )
    return counts


def _integrity(session: Session) -> dict[str, Any]:
    connection = session.connection()
    quick_check = [row[0] for row in connection.exec_driver_sql("PRAGMA quick_check").all()]
    foreign_keys = [
        list(row) for row in connection.exec_driver_sql("PRAGMA foreign_key_check").all()
    ]
    return {
        "quickCheck": quick_check,
        "foreignKeyViolations": len(foreign_keys),
        "foreignKeyExamples": foreign_keys[:10],
        "ok": quick_check == ["ok"] and not foreign_keys,
    }


def _backup_files(database_path: Path | None) -> list[dict[str, Any]]:
    if database_path is None:
        return []
    files = sorted(
        database_path.parent.glob("backup-before-*.db"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    return [
        {
            "name": path.name,
            "path": str(path),
            "bytes": path.stat().st_size,
            "modifiedAt": datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat(),
        }
        for path in files[:2]
    ]


def closed_reappeared(session: Session, *, limit: int = 10) -> dict[str, Any]:
    statement = (
        select(Job)
        .join(SearchObservation, SearchObservation.job_id == Job.id)
        .where(
            Job.lifecycle_status == "closed",
            Job.lifecycle_changed_at.is_not(None),
            SearchObservation.seen_at > Job.lifecycle_changed_at,
        )
        .distinct()
        .order_by(Job.last_seen_at.desc(), Job.id.desc())
    )
    total = int(session.scalar(select(func.count()).select_from(statement.subquery())) or 0)
    jobs = list(session.scalars(statement.limit(limit)))
    return {
        "count": total,
        "items": [
            {
                "jobId": job.id,
                "source": job.source,
                "title": job.title,
                "company": job.company,
                "canonicalUrl": job.canonical_url,
                "closedAt": (
                    _aware(job.lifecycle_changed_at).isoformat()
                    if job.lifecycle_changed_at
                    else None
                ),
                "lastSeenAt": _aware(job.last_seen_at).isoformat(),
            }
            for job in jobs
        ],
    }


def lifecycle_counts(session: Session) -> list[dict[str, Any]]:
    raw = {
        (source, status): count
        for source, status, count in session.execute(
            select(Job.source, Job.lifecycle_status, func.count(Job.id)).group_by(
                Job.source, Job.lifecycle_status
            )
        )
    }
    return [
        {
            "source": source,
            "counts": {status: int(raw.get((source, status), 0)) for status in LIFECYCLE_STATUSES},
        }
        for source in _enabled_sources()
    ]


def stale_preview(session: Session, *, now: datetime | None = None) -> dict[str, Any]:
    current = _aware(now or datetime.now(UTC))
    sites: list[dict[str, Any]] = []
    for source in _enabled_sources():
        if site_config(source).active_window_days > 0:
            status = stale_window_status(session, source=source, now=current)
            sites.append({"criterion": "stale_window", **status.to_dict()})
            continue
        next_absence = int(
            session.scalar(
                select(func.count(Job.id)).where(
                    Job.source == source,
                    Job.lifecycle_status == "active",
                    Job.missing_streak == 1,
                )
            )
            or 0
        )
        suspected = int(
            session.scalar(
                select(func.count(Job.id)).where(
                    Job.source == source,
                    Job.lifecycle_status == "suspected_closed",
                    Job.lifecycle_evidence == "absence",
                )
            )
            or 0
        )
        sites.append(
            {
                "source": source,
                "criterion": "absence",
                "nextAbsenceWouldSuspect": next_absence,
                "suspected": suspected,
            }
        )
    return {"generatedAt": current.isoformat(), "sites": sites}


def maintenance_summary(
    session: Session,
    *,
    now: datetime | None = None,
    database_path: Path | None = None,
) -> dict[str, Any]:
    current = _aware(now or datetime.now(UTC))
    path = database_path if database_path is not None else _database_path(session)
    raw_total = int(session.scalar(select(func.count(RawResponse.id))) or 0)
    snapshot_total = int(session.scalar(select(func.count(JobSnapshot.id))) or 0)
    return {
        "generatedAt": current.isoformat(),
        "databaseBytes": path.stat().st_size if path and path.exists() else 0,
        "rawResponses": raw_total,
        "jobSnapshots": snapshot_total,
        "lifecycle": lifecycle_counts(session),
        "suspectedPending": int(
            session.scalar(
                select(func.count(Job.id)).where(Job.lifecycle_status == "suspected_closed")
            )
            or 0
        ),
        "closedReappeared": closed_reappeared(session),
        "latestBackup": (_backup_files(path) or [None])[0],
        "stalePreview": stale_preview(session, now=current),
    }


def maintenance_report(
    session: Session,
    *,
    now: datetime | None = None,
    database_path: Path | None = None,
) -> dict[str, Any]:
    current = _aware(now or datetime.now(UTC))
    path = database_path if database_path is not None else _database_path(session)
    summary = maintenance_summary(session, now=current, database_path=path)
    growth: dict[str, dict[str, int]] = {}
    for name, model, column in (
        ("rawResponses", RawResponse, RawResponse.received_at),
        ("jobSnapshots", JobSnapshot, JobSnapshot.captured_at),
        ("jobRefreshEvents", JobRefreshEvent, JobRefreshEvent.observed_at),
    ):
        growth[name] = {
            str(days): int(
                session.scalar(
                    select(func.count(model.id)).where(column >= current - timedelta(days=days))
                )
                or 0
            )
            for days in (7, 30)
        }
    old_snapshots = int(
        session.scalar(
            select(func.count(JobSnapshot.id)).where(
                JobSnapshot.captured_at < current - timedelta(days=90)
            )
        )
        or 0
    )
    return {
        **summary,
        "tableCounts": _table_counts(session),
        "growth": growth,
        "integrity": _integrity(session),
        "backups": _backup_files(path),
        "retentionProposal": {
            "action": "report_only",
            "snapshotRowsOlderThan90Days": old_snapshots,
            "estimatedBytes": (
                round(summary["databaseBytes"] * old_snapshots / max(summary["jobSnapshots"], 1))
            ),
            "note": "No rows are removed; create a separate approved task before retention changes.",
        },
    }


def verify_database(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"path": str(path), "exists": False, "ok": False, "error": "not_found"}
    engine = create_read_only_engine(path)
    try:
        with Session(engine) as session:
            integrity = _integrity(session)
            tables = set(inspect(session.connection()).get_table_names())
            schema_version = (
                session.connection()
                .exec_driver_sql("SELECT MAX(version) FROM schema_version")
                .scalar_one_or_none()
                if "schema_version" in tables
                else None
            )
            return {
                "path": str(path),
                "exists": True,
                "bytes": path.stat().st_size,
                "schemaVersion": schema_version,
                "ok": integrity["ok"] and {"jobs", "job_snapshots", "schema_version"} <= tables,
                "integrity": integrity,
                "requiredTablesPresent": {
                    "jobs": "jobs" in tables,
                    "jobSnapshots": "job_snapshots" in tables,
                    "schemaVersion": "schema_version" in tables,
                },
            }
    except (OSError, sqlite3.DatabaseError) as error:
        return {
            "path": str(path),
            "exists": True,
            "ok": False,
            "error": type(error).__name__,
        }
    finally:
        engine.dispose()


def maintenance_verify(database_path: Path) -> dict[str, Any]:
    backups = _backup_files(database_path)
    current = verify_database(database_path)
    latest = verify_database(Path(backups[0]["path"])) if backups else None
    return {
        "current": current,
        "latestBackup": latest,
        "ok": bool(current["ok"] and latest is not None and latest["ok"]),
    }


def run_read_only_maintenance(command: str) -> dict[str, Any]:
    path = configured_database_path()
    if command == "verify":
        return maintenance_verify(path)
    if not path.exists():
        raise FileNotFoundError(path)
    engine = create_read_only_engine(path)
    try:
        with Session(engine) as session:
            if command == "report":
                return maintenance_report(session, database_path=path)
            if command == "stale-preview":
                return stale_preview(session)
    finally:
        engine.dispose()
    raise ValueError(f"unknown maintenance command: {command}")
