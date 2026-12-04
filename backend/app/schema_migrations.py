from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from sqlalchemy import Connection, Engine, inspect, text

from app.services.dedup import job_fingerprint
from app.services.description_parser import split_job_description
from app.services.location import normalize_location
from app.sources.config import site_configs

logger = logging.getLogger("job_hunter.database.migrations")


def _readable_json(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        parsed: Any = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return value
    return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))


def _columns(connection: Connection, table: str) -> set[str]:
    return {column["name"] for column in inspect(connection).get_columns(table)}


def _add_columns(
    connection: Connection,
    table: str,
    definitions: dict[str, str],
) -> list[str]:
    existing = _columns(connection, table)
    added: list[str] = []
    for name, definition in definitions.items():
        if name in existing:
            continue
        connection.exec_driver_sql(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {definition}')
        added.append(f"{table}.{name}")
    return added


def _migration_001_legacy_cleanup(connection: Connection) -> dict[str, int | list[str]]:
    added_columns = _add_columns(
        connection,
        "jobs",
        {
            "responsibilities": "TEXT",
            "requirements": "TEXT",
            "city": "VARCHAR(100)",
            "district": "VARCHAR(100)",
            "address": "TEXT",
        },
    )
    descriptions_updated = 0
    json_values_updated = 0
    locations_updated = 0
    unknown_location_count = 0
    required = {
        "id",
        "description",
        "responsibilities",
        "requirements",
        "tags",
        "benefits",
        "city",
        "district",
        "address",
    }
    if required <= _columns(connection, "jobs"):
        rows = connection.execute(
            text(
                "SELECT id, description, responsibilities, requirements, tags, benefits, "
                "city, district, address FROM jobs"
            )
        ).mappings()
        for row in rows:
            parsed = split_job_description(row["description"])
            normalized_tags = _readable_json(row["tags"])
            normalized_benefits = _readable_json(row["benefits"])
            location = normalize_location(row["city"], row["district"], row["address"])
            values = {
                "id": row["id"],
                "description": parsed.description if parsed else row["description"],
                "responsibilities": row["responsibilities"]
                or (parsed.responsibilities if parsed else None),
                "requirements": row["requirements"] or (parsed.requirements if parsed else None),
                "tags": normalized_tags,
                "benefits": normalized_benefits,
                "city": location.city,
                "district": location.district,
                "address": location.address,
            }
            if (
                values["description"] != row["description"]
                or values["responsibilities"] != row["responsibilities"]
                or values["requirements"] != row["requirements"]
            ):
                descriptions_updated += 1
            if normalized_tags != row["tags"] or normalized_benefits != row["benefits"]:
                json_values_updated += 1
            if (location.city, location.district, location.address) != (
                row["city"],
                row["district"],
                row["address"],
            ):
                locations_updated += 1
            if (row["city"] or row["district"] or row["address"]) and location.city is None:
                unknown_location_count += 1
            connection.execute(
                text(
                    "UPDATE jobs SET description=:description, "
                    "responsibilities=:responsibilities, requirements=:requirements, "
                    "tags=:tags, benefits=:benefits, city=:city, district=:district, "
                    "address=:address WHERE id=:id"
                ),
                values,
            )

    if inspect(connection).has_table("job_snapshots"):
        snapshot_columns = _columns(connection, "job_snapshots")
        if {"id", "raw_json"} <= snapshot_columns:
            snapshot_rows = connection.execute(
                text("SELECT id, raw_json FROM job_snapshots")
            ).mappings()
            for row in snapshot_rows:
                normalized = _readable_json(row["raw_json"])
                if normalized != row["raw_json"]:
                    json_values_updated += 1
                    connection.execute(
                        text("UPDATE job_snapshots SET raw_json=:raw_json WHERE id=:id"),
                        {"id": row["id"], "raw_json": normalized},
                    )

    return {
        "added_columns": added_columns,
        "descriptions_updated": descriptions_updated,
        "json_values_updated": json_values_updated,
        "locations_updated": locations_updated,
        "unknown_location_count": unknown_location_count,
    }


def _migration_002_v2_schema(connection: Connection) -> dict[str, int | list[str]]:
    added_columns = _add_columns(
        connection,
        "jobs",
        {
            "company_id": "INTEGER REFERENCES companies(id)",
            "recruiter_id": "INTEGER REFERENCES recruiters(id)",
            "city_code": "VARCHAR(32)",
            "business_area": "VARCHAR(100)",
            "lat": "FLOAT",
            "lng": "FLOAT",
            "job_type": "VARCHAR(50)",
            "platform_category": "VARCHAR(100)",
            "headcount": "INTEGER",
            "posted_at": "DATETIME",
            "skills_json": "JSON NOT NULL DEFAULT '[]'",
            "capture_method": "VARCHAR(16) NOT NULL DEFAULT 'dom'",
            "detail_fetched_at": "DATETIME",
            "parser_version": "VARCHAR(32)",
            "relevance": "VARCHAR(16)",
            "subtype": "VARCHAR(50)",
            "exclude_flags_json": "JSON NOT NULL DEFAULT '[]'",
            "is_agency": "BOOLEAN",
            "anonymous_code": "INTEGER",
            "rule_version": "VARCHAR(32)",
            "job_valid_status": "INTEGER",
            "invalid_status": "BOOLEAN",
            "job_status_desc": "VARCHAR(100)",
            "seen_days": "INTEGER NOT NULL DEFAULT 1",
            "seen_run_count": "INTEGER NOT NULL DEFAULT 0",
            "missing_streak": "INTEGER NOT NULL DEFAULT 0",
            "lifecycle_status": "VARCHAR(32) NOT NULL DEFAULT 'active'",
            "closed_at": "DATETIME",
            "repost_of_job_id": "INTEGER REFERENCES jobs(id)",
        },
    )
    if inspect(connection).has_table("job_snapshots"):
        added_columns.extend(
            _add_columns(
                connection,
                "job_snapshots",
                {
                    "changed_fields": "JSON NOT NULL DEFAULT '[]'",
                    "salary_min": "FLOAT",
                    "salary_max": "FLOAT",
                    "recruiter_id": "INTEGER REFERENCES recruiters(id)",
                    "parser_version": "VARCHAR(32)",
                },
            )
        )

    fingerprints_updated = 0
    required = {"id", "company", "title", "city", "fingerprint"}
    if required <= _columns(connection, "jobs"):
        rows = connection.execute(
            text("SELECT id, company, title, city, fingerprint FROM jobs")
        ).mappings()
        for row in rows:
            fingerprint = job_fingerprint(
                company=row["company"], title=row["title"], city=row["city"]
            )
            if fingerprint != row["fingerprint"]:
                connection.execute(
                    text("UPDATE jobs SET fingerprint=:fingerprint WHERE id=:id"),
                    {"id": row["id"], "fingerprint": fingerprint},
                )
                fingerprints_updated += 1

    return {"added_columns": added_columns, "fingerprints_updated": fingerprints_updated}


def _normalized_filters(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return {}
    if not isinstance(value, dict):
        return {}
    normalized: dict[str, Any] = {}
    for key, item in value.items():
        if item is None or (isinstance(item, str) and not item.strip()):
            continue
        if isinstance(item, list):
            item = [
                child
                for child in item
                if child is not None and not (isinstance(child, str) and not child.strip())
            ]
            if not item:
                continue
        normalized[str(key)] = item
    return normalized


def _migration_003_m3_passive_fixes(connection: Connection) -> dict[str, int | bool]:
    connection.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS interaction_events ("
        "id INTEGER PRIMARY KEY, source VARCHAR(32) NOT NULL, "
        "job_id INTEGER REFERENCES jobs(id), recruiter_id INTEGER REFERENCES recruiters(id), "
        "company_id INTEGER REFERENCES companies(id), event_type VARCHAR(32) NOT NULL, "
        "origin VARCHAR(16) NOT NULL CHECK (origin IN ('user', 'auto')), "
        "page_load_id VARCHAR(128), "
        "occurred_at DATETIME NOT NULL)"
    )
    for name, column in (
        ("ix_interaction_events_job_id", "job_id"),
        ("ix_interaction_events_recruiter_id", "recruiter_id"),
        ("ix_interaction_events_company_id", "company_id"),
        ("ix_interaction_events_page_load_id", "page_load_id"),
    ):
        connection.exec_driver_sql(
            f'CREATE INDEX IF NOT EXISTS "{name}" ON interaction_events ("{column}")'
        )

    runs_updated = 0
    queries_relinked = 0
    required_tables = {"search_runs", "search_queries", "search_terms"}
    if required_tables <= set(inspect(connection).get_table_names()):
        queries = (
            connection.execute(
                text(
                    "SELECT q.id, q.source, q.city_code, q.filters_json, t.term "
                    "FROM search_queries q JOIN search_terms t ON t.id=q.term_id"
                )
            )
            .mappings()
            .all()
        )
        runs = connection.execute(
            text("SELECT id, term, city_code, filters_json, query_id FROM search_runs")
        ).mappings()
        for run in runs:
            normalized_term = run["term"].strip() if isinstance(run["term"], str) else run["term"]
            filters = _normalized_filters(run["filters_json"])
            filters_json = json.dumps(filters, ensure_ascii=False, separators=(",", ":"))
            query_id = next(
                (
                    query["id"]
                    for query in queries
                    if query["source"] == "boss"
                    and query["city_code"] == run["city_code"]
                    and isinstance(normalized_term, str)
                    and query["term"].casefold() == normalized_term.casefold()
                    and _normalized_filters(query["filters_json"]) == filters
                ),
                None,
            )
            old_filters = _normalized_filters(run["filters_json"])
            filter_changed = filters_json != json.dumps(
                old_filters, ensure_ascii=False, separators=(",", ":")
            ) or (isinstance(run["filters_json"], str) and run["filters_json"] != filters_json)
            term_changed = normalized_term != run["term"]
            if term_changed or filter_changed or query_id != run["query_id"]:
                connection.execute(
                    text(
                        "UPDATE search_runs SET term=:term, filters_json=:filters_json, "
                        "query_id=:query_id "
                        "WHERE id=:id"
                    ),
                    {
                        "id": run["id"],
                        "term": normalized_term,
                        "filters_json": filters_json,
                        "query_id": query_id,
                    },
                )
                runs_updated += 1
            if query_id != run["query_id"]:
                queries_relinked += 1
    return {
        "interaction_events_ready": True,
        "runs_updated": runs_updated,
        "queries_relinked": queries_relinked,
    }


def _migration_004_risk_guard(connection: Connection) -> dict[str, int | list[str]]:
    added_columns = _add_columns(
        connection,
        "interaction_events",
        {"endpoint_key": "VARCHAR(50)"},
    )
    connection.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS risk_events ("
        "id INTEGER PRIMARY KEY, source VARCHAR(32) NOT NULL, kind VARCHAR(32) NOT NULL, "
        "level INTEGER NOT NULL CHECK (level BETWEEN 0 AND 3), "
        "origin VARCHAR(32) NOT NULL, occurred_at DATETIME NOT NULL, "
        "detail_json JSON NOT NULL, context_json JSON NOT NULL)"
    )
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_risk_events_source ON risk_events (source)"
    )
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_risk_events_occurred_at ON risk_events (occurred_at)"
    )
    connection.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS risk_permits ("
        "id VARCHAR(36) PRIMARY KEY, source VARCHAR(32) NOT NULL, "
        "owner_id VARCHAR(128) NOT NULL, reserved_at DATETIME NOT NULL, "
        "expires_at DATETIME NOT NULL, consumed_at DATETIME, status VARCHAR(16) NOT NULL)"
    )
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_risk_permits_source ON risk_permits (source)"
    )
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_risk_permits_expires_at ON risk_permits (expires_at)"
    )

    imported = (
        ("verification", 1, "2026-10-14 06:29:00", "observed verification"),
        ("verification", 1, "2026-10-14 15:58:00", "user-reported estimated time"),
        ("forced_logout", 3, "2026-10-14 16:41:54", "observed forced logout"),
    )
    imported_count = 0
    for kind, level, occurred_at, note in imported:
        existing = connection.scalar(
            text(
                "SELECT id FROM risk_events WHERE source='boss' AND kind=:kind "
                "AND level=:level AND origin='imported' AND occurred_at=:occurred_at LIMIT 1"
            ),
            {"kind": kind, "level": level, "occurred_at": occurred_at},
        )
        if existing is not None:
            continue
        connection.execute(
            text(
                "INSERT INTO risk_events "
                "(source,kind,level,origin,occurred_at,detail_json,context_json) "
                "VALUES ('boss',:kind,:level,'imported',:occurred_at,:detail_json,'{}')"
            ),
            {
                "kind": kind,
                "level": level,
                "occurred_at": occurred_at,
                "detail_json": json.dumps({"note": note}, separators=(",", ":")),
            },
        )
        imported_count += 1

    connection.exec_driver_sql("DROP VIEW IF EXISTS site_activity_daily")
    connection.exec_driver_sql(
        "CREATE VIEW site_activity_daily AS "
        "WITH raw AS ("
        " SELECT date(received_at, 'localtime') AS activity_date, source, endpoint_key, "
        " count(*) AS request_count FROM raw_responses "
        " WHERE endpoint_key IN ('search','detail','detail_dom') "
        " GROUP BY activity_date, source, endpoint_key"
        "), interactions AS ("
        " SELECT date(occurred_at, 'localtime') AS activity_date, source, endpoint_key, "
        " sum(CASE WHEN origin='user' THEN 1 ELSE 0 END) AS user_count, "
        " sum(CASE WHEN origin='auto' THEN 1 ELSE 0 END) AS auto_count "
        " FROM interaction_events WHERE event_type='viewed_detail' AND endpoint_key IS NOT NULL "
        " GROUP BY activity_date, source, endpoint_key"
        ") SELECT raw.activity_date, raw.source, raw.endpoint_key, raw.request_count, "
        " coalesce(interactions.user_count,0) AS user_count, "
        " coalesce(interactions.auto_count,0) AS auto_count "
        " FROM raw LEFT JOIN interactions ON interactions.activity_date=raw.activity_date "
        " AND interactions.source=raw.source AND interactions.endpoint_key=raw.endpoint_key"
    )
    return {"added_columns": added_columns, "imported_events": imported_count}


def _migration_005_site_timezones(connection: Connection) -> dict[str, int]:
    """Rebuild daily activity with the same configured timezone used by risk budgets."""

    modifiers = {
        source: config.sqlite_timezone_modifier for source, config in site_configs().items()
    }
    for modifier in modifiers.values():
        if not modifier or any(
            character not in "+- 0123456789hoursminutes" for character in modifier
        ):
            raise ValueError(f"invalid SQLite timezone modifier: {modifier}")
    cases = " ".join(f"WHEN '{source}' THEN '{modifier}'" for source, modifier in modifiers.items())

    def local_date(column: str) -> str:
        return f"date({column}, CASE source {cases} ELSE '+0 hours' END)"

    connection.exec_driver_sql("DROP VIEW IF EXISTS site_activity_daily")
    connection.exec_driver_sql(
        "CREATE VIEW site_activity_daily AS "
        "WITH raw AS ("
        f" SELECT {local_date('received_at')} AS activity_date, source, endpoint_key, "
        " count(*) AS request_count FROM raw_responses "
        " WHERE endpoint_key IN ('search','detail','detail_dom') "
        " GROUP BY activity_date, source, endpoint_key"
        "), interactions AS ("
        f" SELECT {local_date('occurred_at')} AS activity_date, source, endpoint_key, "
        " sum(CASE WHEN origin='user' THEN 1 ELSE 0 END) AS user_count, "
        " sum(CASE WHEN origin='auto' THEN 1 ELSE 0 END) AS auto_count "
        " FROM interaction_events WHERE event_type='viewed_detail' AND endpoint_key IS NOT NULL "
        " GROUP BY activity_date, source, endpoint_key"
        ") SELECT raw.activity_date, raw.source, raw.endpoint_key, raw.request_count, "
        " coalesce(interactions.user_count,0) AS user_count, "
        " coalesce(interactions.auto_count,0) AS auto_count "
        " FROM raw LEFT JOIN interactions ON interactions.activity_date=raw.activity_date "
        " AND interactions.source=raw.source AND interactions.endpoint_key=raw.endpoint_key"
    )
    return {"configured_sources": len(modifiers)}


def _migration_007_weekly_lifecycle(connection: Connection) -> dict[str, int | list[str]]:
    added_columns = _add_columns(
        connection,
        "jobs",
        {
            "first_seen_week": "VARCHAR(10)",
            "last_seen_week": "VARCHAR(10)",
            "seen_weeks": "INTEGER NOT NULL DEFAULT 0",
            "missing_weeks": "INTEGER NOT NULL DEFAULT 0",
            "lifecycle_changed_at": "DATETIME",
            "salary_change_count": "INTEGER NOT NULL DEFAULT 0",
            "jd_change_count": "INTEGER NOT NULL DEFAULT 0",
            "repost_count": "INTEGER NOT NULL DEFAULT 0",
        },
    )
    connection.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS weekly_cycles ("
        "id INTEGER PRIMARY KEY, week_start VARCHAR(10) NOT NULL, "
        "source VARCHAR(32) NOT NULL, term VARCHAR(100) NOT NULL, "
        "term_key VARCHAR(100) NOT NULL, status VARCHAR(24) NOT NULL, "
        "run_count INTEGER NOT NULL, completed_run_count INTEGER NOT NULL, "
        "truncated_run_count INTEGER NOT NULL, observed_job_count INTEGER NOT NULL, "
        "platform_total INTEGER, settled_at DATETIME NOT NULL, "
        "CONSTRAINT uq_weekly_cycle UNIQUE (week_start, source, term_key))"
    )
    connection.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS job_weekly_states ("
        "id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE, "
        "week_start VARCHAR(10) NOT NULL, outcome VARCHAR(16) NOT NULL, "
        "lifecycle_status VARCHAR(32) NOT NULL, settled_at DATETIME NOT NULL, "
        "CONSTRAINT uq_job_weekly_state UNIQUE (job_id, week_start))"
    )
    for name, table, column in (
        ("ix_jobs_first_seen_week", "jobs", "first_seen_week"),
        ("ix_jobs_last_seen_week", "jobs", "last_seen_week"),
        ("ix_weekly_cycles_week_start", "weekly_cycles", "week_start"),
        ("ix_weekly_cycles_source", "weekly_cycles", "source"),
        ("ix_job_weekly_states_job_id", "job_weekly_states", "job_id"),
        ("ix_job_weekly_states_week_start", "job_weekly_states", "week_start"),
    ):
        connection.exec_driver_sql(f'CREATE INDEX IF NOT EXISTS "{name}" ON "{table}" ("{column}")')

    modifiers = {
        source: config.sqlite_timezone_modifier for source, config in site_configs().items()
    }
    cases = " ".join(f"WHEN '{source}' THEN '{modifier}'" for source, modifier in modifiers.items())
    timezone_modifier = (
        f"CASE source {cases} ELSE '+0 hours' END"
        if "source" in _columns(connection, "jobs")
        else "'+0 hours'"
    )
    backfilled = connection.execute(
        text(
            "UPDATE jobs SET "
            f"first_seen_week = date(first_seen_at, {timezone_modifier}, "
            f"'-' || ((cast(strftime('%w', first_seen_at, {timezone_modifier}) "
            "as integer) + 6) % 7) || ' days'), "
            f"last_seen_week = date(last_seen_at, {timezone_modifier}, "
            f"'-' || ((cast(strftime('%w', last_seen_at, {timezone_modifier}) "
            "as integer) + 6) % 7) || ' days'), "
            "seen_weeks = CASE WHEN seen_weeks=0 THEN 1 ELSE seen_weeks END "
            "WHERE first_seen_week IS NULL OR last_seen_week IS NULL OR seen_weeks=0"
        )
    ).rowcount
    return {"added_columns": added_columns, "jobs_backfilled": backfilled}


def _migration_006_job51_unique_urls(connection: Connection) -> dict[str, int]:
    """Give 51job jobs on generic detail pages a per-job canonical URL (T-20261016-012).

    The old URL normaliser dropped the query string, so every job on ``/detail.html?jobid=``
    collapsed to one URL. Rows whose URL lacks their own job ID get ``?jobid=<id>`` back.
    """

    inspector = inspect(connection)
    if "jobs" not in inspector.get_table_names():
        return {"job51_urls_fixed": 0}
    columns = {column["name"] for column in inspector.get_columns("jobs")}
    if not {"source", "source_job_id", "canonical_url"} <= columns:
        return {"job51_urls_fixed": 0}
    rows = (
        connection.execute(
            text("SELECT id, source_job_id, canonical_url FROM jobs WHERE source='job51'")
        )
        .mappings()
        .all()
    )
    fixed = 0
    for row in rows:
        job_id, url = row["source_job_id"], row["canonical_url"] or ""
        if not job_id or job_id in url:
            continue
        base = url.split("?", 1)[0] or "https://jobs.51job.com/detail.html"
        connection.execute(
            text("UPDATE jobs SET canonical_url=:url WHERE id=:id"),
            {"url": f"{base}?jobid={job_id}", "id": row["id"]},
        )
        fixed += 1
    return {"job51_urls_fixed": fixed}


def _migration_008_list_automation_activity(connection: Connection) -> dict[str, int]:
    """Count automated list navigation alongside captured site activity."""

    modifiers = {
        source: config.sqlite_timezone_modifier for source, config in site_configs().items()
    }
    cases = " ".join(f"WHEN '{source}' THEN '{modifier}'" for source, modifier in modifiers.items())

    def local_date(column: str) -> str:
        return f"date({column}, CASE source {cases} ELSE '+0 hours' END)"

    connection.exec_driver_sql("DROP VIEW IF EXISTS site_activity_daily")
    connection.exec_driver_sql(
        "CREATE VIEW site_activity_daily AS "
        "WITH raw AS ("
        f" SELECT {local_date('received_at')} AS activity_date, source, endpoint_key, "
        " count(*) AS request_count FROM raw_responses "
        " WHERE endpoint_key IN ('search','detail','detail_dom') "
        " GROUP BY activity_date, source, endpoint_key"
        "), interactions AS ("
        f" SELECT {local_date('occurred_at')} AS activity_date, source, endpoint_key, "
        " sum(CASE WHEN origin='user' THEN 1 ELSE 0 END) AS user_count, "
        " sum(CASE WHEN origin='auto' THEN 1 ELSE 0 END) AS auto_count "
        " FROM interaction_events WHERE endpoint_key IS NOT NULL "
        " GROUP BY activity_date, source, endpoint_key"
        ") SELECT raw.activity_date, raw.source, raw.endpoint_key, raw.request_count, "
        " coalesce(interactions.user_count,0) AS user_count, "
        " coalesce(interactions.auto_count,0) AS auto_count "
        " FROM raw LEFT JOIN interactions ON interactions.activity_date=raw.activity_date "
        " AND interactions.source=raw.source AND interactions.endpoint_key=raw.endpoint_key"
    )
    return {"configured_sources": len(modifiers)}


def _migration_009_sprint_priority_rules(connection: Connection) -> dict[str, int]:
    """Persist sprint settings, downstream priority and rule evidence."""

    columns = {row[1] for row in connection.exec_driver_sql("PRAGMA table_info(jobs)").all()}
    added = 0
    if "flag_evidence_json" not in columns:
        connection.exec_driver_sql(
            "ALTER TABLE jobs ADD COLUMN flag_evidence_json JSON NOT NULL DEFAULT '{}'"
        )
        added = 1
    connection.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS automation_settings ("
        "source VARCHAR(32) PRIMARY KEY, sprint_enabled BOOLEAN NOT NULL DEFAULT 0, "
        "sprint_daily_cap INTEGER NOT NULL, updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    connection.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS annotations ("
        "id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE, "
        "namespace VARCHAR(64) NOT NULL, key VARCHAR(64) NOT NULL, value_json JSON NOT NULL DEFAULT '{}', "
        "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
        "CONSTRAINT uq_annotations_job_namespace_key UNIQUE(job_id, namespace, key))"
    )
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_annotations_job_id ON annotations(job_id)"
    )
    return {"job_columns_added": added}


def _migration_010_daily_plan_state(connection: Connection) -> dict[str, int]:
    connection.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS daily_plan_task_states ("
        "id INTEGER PRIMARY KEY, local_date VARCHAR(10) NOT NULL, task_id VARCHAR(255) NOT NULL, "
        "source VARCHAR(32) NOT NULL, status VARCHAR(16) NOT NULL, stop_reason VARCHAR(32), "
        "pages_used INTEGER NOT NULL DEFAULT 0, completed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
        "CONSTRAINT uq_daily_plan_task_date_id UNIQUE(local_date, task_id))"
    )
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_daily_plan_task_states_local_date ON daily_plan_task_states(local_date)"
    )
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_daily_plan_task_states_source ON daily_plan_task_states(source)"
    )
    return {"daily_plan_state_ready": 1}


def _migration_011_adaptive_jd_rate(connection: Connection) -> dict[str, int]:
    """Adaptive hourly JD rate: user maximum, current rate and when it last changed."""

    columns = {
        row[1] for row in connection.exec_driver_sql("PRAGMA table_info(automation_settings)").all()
    }
    added = 0
    for name, ddl in (
        ("hourly_max", "INTEGER"),
        ("hourly_current", "INTEGER"),
        ("rate_changed_at", "DATETIME"),
    ):
        if name not in columns:
            connection.exec_driver_sql(f"ALTER TABLE automation_settings ADD COLUMN {name} {ddl}")
            added += 1
    return {"automation_columns_added": added}


def _migration_012_adaptive_rate_memory(connection: Connection) -> dict[str, int]:
    """Remember the safe ceiling after an adaptive-site risk event (D-050)."""

    columns = {
        row[1] for row in connection.exec_driver_sql("PRAGMA table_info(automation_settings)").all()
    }
    added = 0
    for name, ddl in (("ceiling_rate", "INTEGER"), ("ceiling_until", "DATETIME")):
        if name not in columns:
            connection.exec_driver_sql(f"ALTER TABLE automation_settings ADD COLUMN {name} {ddl}")
            added += 1
    return {"automation_columns_added": added}


def _migration_013_lifecycle_evidence(connection: Connection) -> dict[str, int | list[str]]:
    """Persist lifecycle evidence and every status change (D-051)."""

    added_columns = _add_columns(
        connection,
        "jobs",
        {
            "lifecycle_changed_at": "DATETIME",
            "lifecycle_evidence": "VARCHAR(32)",
            "lifecycle_note": "VARCHAR(50)",
        },
    )
    connection.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS job_lifecycle_events ("
        "id INTEGER PRIMARY KEY, "
        "job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE, "
        "from_status VARCHAR(32) NOT NULL, to_status VARCHAR(32) NOT NULL, "
        "evidence VARCHAR(32) NOT NULL, note VARCHAR(50), occurred_at DATETIME NOT NULL)"
    )
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_job_lifecycle_events_job_id ON job_lifecycle_events (job_id)"
    )
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_job_lifecycle_events_occurred_at "
        "ON job_lifecycle_events (occurred_at)"
    )
    return {"added_columns": added_columns, "lifecycle_events_ready": 1}


def _migration_014_flow_runtime(connection: Connection) -> dict[str, int | list[str]]:
    """Persist resumable one-site collection flows without removing legacy state."""

    connection.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS flow_runs ("
        "id INTEGER PRIMARY KEY, flow VARCHAR(64) NOT NULL, site VARCHAR(32) NOT NULL, "
        "trigger VARCHAR(16) NOT NULL, mode VARCHAR(16) NOT NULL, local_date VARCHAR(10) NOT NULL, "
        "status VARCHAR(16) NOT NULL, current_task_run_id INTEGER, started_at DATETIME, "
        "ended_at DATETIME, stop_reason VARCHAR(32), stats_json JSON NOT NULL DEFAULT '{}', "
        "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
        "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
        "CONSTRAINT uq_flow_runs_day_mode UNIQUE(flow, site, local_date, mode))"
    )
    connection.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS task_runs ("
        "id INTEGER PRIMARY KEY, flow_run_id INTEGER NOT NULL REFERENCES flow_runs(id) ON DELETE CASCADE, "
        "kind VARCHAR(16) NOT NULL, site VARCHAR(32) NOT NULL, term VARCHAR(100), "
        "filters_json JSON NOT NULL DEFAULT '{}', filters_key TEXT NOT NULL DEFAULT '{}', "
        "status VARCHAR(16) NOT NULL, pages INTEGER NOT NULL DEFAULT 0, jobs INTEGER NOT NULL DEFAULT 0, "
        "new_jobs INTEGER NOT NULL DEFAULT 0, jd_count INTEGER NOT NULL DEFAULT 0, "
        "stop_reason VARCHAR(32), checkpoint_json JSON NOT NULL DEFAULT '{}', "
        "started_at DATETIME, ended_at DATETIME, created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
        "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
        "CONSTRAINT uq_task_runs_natural UNIQUE(flow_run_id, kind, term, filters_key))"
    )
    for statement in (
        "CREATE INDEX IF NOT EXISTS ix_flow_runs_site ON flow_runs(site)",
        "CREATE INDEX IF NOT EXISTS ix_flow_runs_local_date ON flow_runs(local_date)",
        "CREATE INDEX IF NOT EXISTS ix_task_runs_flow_run_id ON task_runs(flow_run_id)",
        "CREATE INDEX IF NOT EXISTS ix_task_runs_site ON task_runs(site)",
    ):
        connection.exec_driver_sql(statement)
    added_columns: list[str] = []
    if inspect(connection).has_table("search_runs"):
        added_columns = _add_columns(
            connection,
            "search_runs",
            {"task_run_id": "INTEGER REFERENCES task_runs(id)"},
        )
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_search_runs_task_run_id ON search_runs(task_run_id)"
        )

    legacy_flows = 0
    legacy_tasks = 0
    if inspect(connection).has_table("daily_plan_task_states"):
        pairs = connection.exec_driver_sql(
            "SELECT DISTINCT source, local_date FROM daily_plan_task_states"
        ).all()
        for source, local_date in pairs:
            connection.execute(
                text(
                    "INSERT OR IGNORE INTO flow_runs "
                    "(flow, site, trigger, mode, local_date, status, stop_reason, stats_json, "
                    "created_at, updated_at) "
                    "VALUES ('legacy_daily_plan', :site, 'migration', 'daily', :local_date, "
                    "'completed', 'migrated', :stats, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                ),
                {
                    "site": source,
                    "local_date": local_date,
                    "stats": json.dumps({"migrated": True}, separators=(",", ":")),
                },
            )
            legacy_flows += int(connection.exec_driver_sql("SELECT changes()").scalar_one() > 0)
            flow_id = connection.execute(
                text(
                    "SELECT id FROM flow_runs WHERE flow='legacy_daily_plan' AND site=:site "
                    "AND local_date=:local_date AND mode='daily'"
                ),
                {"site": source, "local_date": local_date},
            ).scalar_one()
            rows = connection.execute(
                text(
                    "SELECT task_id, status, stop_reason, pages_used, completed_at "
                    "FROM daily_plan_task_states WHERE source=:site AND local_date=:local_date"
                ),
                {"site": source, "local_date": local_date},
            ).mappings()
            for row in rows:
                status = "completed" if row["status"] == "complete" else row["status"]
                connection.execute(
                    text(
                        "INSERT OR IGNORE INTO task_runs "
                        "(flow_run_id, kind, site, term, filters_json, filters_key, status, pages, "
                        "jobs, new_jobs, jd_count, stop_reason, checkpoint_json, ended_at, created_at, updated_at) VALUES "
                        "(:flow_id, 'list', :site, :term, '{}', :filters_key, :status, :pages, 0, 0, 0, "
                        ":reason, :checkpoint, :ended_at, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                    ),
                    {
                        "flow_id": flow_id,
                        "site": source,
                        "term": row["task_id"][:100],
                        "filters_key": row["task_id"],
                        "status": status,
                        "pages": row["pages_used"],
                        "reason": row["stop_reason"],
                        "checkpoint": json.dumps(
                            {"legacyTaskId": row["task_id"]}, separators=(",", ":")
                        ),
                        "ended_at": row["completed_at"],
                    },
                )
                legacy_tasks += int(connection.exec_driver_sql("SELECT changes()").scalar_one() > 0)
    return {
        "added_columns": added_columns,
        "legacy_flows_copied": legacy_flows,
        "legacy_tasks_copied": legacy_tasks,
    }


def _migration_015_daily_jd_scope(connection: Connection) -> dict[str, int | list[str]]:
    """Remember historical missing JD excluded from automatic daily queues (D-057)."""

    added_columns = _add_columns(
        connection,
        "jobs",
        {"auto_jd_excluded_at": "DATETIME"},
    )
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_jobs_auto_jd_excluded_at ON jobs (auto_jd_excluded_at)"
    )
    return {"added_columns": added_columns}


def _migration_016_job_refresh_events(connection: Connection) -> dict[str, bool]:
    """Keep lightweight posting-time refresh observations outside full snapshots (D-061)."""

    connection.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS job_refresh_events ("
        "id INTEGER PRIMARY KEY, "
        "job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE, "
        "observed_at DATETIME NOT NULL, "
        "posted_at DATETIME NOT NULL, "
        "source VARCHAR(32) NOT NULL, "
        "CONSTRAINT uq_job_refresh_events_observation "
        "UNIQUE (job_id, observed_at, posted_at))"
    )
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_job_refresh_events_job_id ON job_refresh_events (job_id)"
    )
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_job_refresh_events_source_observed "
        "ON job_refresh_events (source, observed_at)"
    )
    return {"table_created": True}


def _migration_017_risk_event_classification(connection: Connection) -> dict[str, int | list[str]]:
    """Add D-063 user-reviewed risk classifications without deleting history."""

    added_columns = _add_columns(
        connection,
        "risk_events",
        {
            "classification": "VARCHAR(20)",
            "classified_at": "DATETIME",
            "user_note": "TEXT",
        },
    )
    # Existing positive risk events were already reviewed and used by the old
    # guard. Preserve that meaning, except for the two disputed BOSS signals
    # called out in D-063. Level-zero activity markers are not risk evidence.
    connection.execute(
        text(
            "UPDATE risk_events SET classification = CASE "
            "WHEN level > 0 THEN 'confirmed_risk' ELSE 'benign' END "
            "WHERE classification IS NULL"
        )
    )
    pending_existing = connection.execute(
        text(
            "UPDATE risk_events SET classification='pending', classified_at=NULL, user_note=NULL "
            "WHERE source='boss' "
            # Match the two disputed production rows by id, kind and time (UTC), so
            # another database that happens to reuse these ids is never touched.
            "AND ((id=4840 AND kind='forced_logout') OR (id=4841 AND kind='rate_limit')) "
            "AND occurred_at >= '2026-10-26 09:17:00' AND occurred_at < '2026-10-26 09:19:00'"
        )
    ).rowcount
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_risk_events_source_classification "
        "ON risk_events (source, classification)"
    )
    return {"added_columns": added_columns, "pending_existing": int(pending_existing or 0)}


def _migration_018_detail_automation_ramp(connection: Connection) -> dict[str, int | list[str]]:
    """Persist the explicitly enabled BOSS detail ramp without reusing sprint fields."""

    added_columns = _add_columns(
        connection,
        "automation_settings",
        {
            "detail_enabled": "BOOLEAN NOT NULL DEFAULT 0",
            "detail_daily_stage": "INTEGER NOT NULL DEFAULT 5",
            "detail_stage_date": "VARCHAR(10)",
            "detail_enabled_at": "DATETIME",
        },
    )
    return {"added_columns": added_columns}


def _migration_019_detail_trigger(connection: Connection) -> dict[str, int | list[str]]:
    """Classify detail triggers without guessing historical manual intent."""

    added_columns = _add_columns(
        connection,
        "interaction_events",
        {"detail_trigger": "VARCHAR(16)"},
    )
    updated = connection.execute(
        text(
            "UPDATE interaction_events SET detail_trigger = CASE "
            "WHEN event_type='viewed_detail' AND origin='auto' THEN 'auto' "
            "WHEN event_type='viewed_detail' THEN 'unknown' ELSE NULL END "
            "WHERE detail_trigger IS NULL"
        )
    ).rowcount
    stages_updated = connection.execute(
        text(
            "UPDATE automation_settings SET detail_daily_stage=50 "
            "WHERE detail_daily_stage IS NULL OR detail_daily_stage NOT IN (50,80)"
        )
    ).rowcount
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_interaction_events_detail_trigger "
        "ON interaction_events (source, event_type, detail_trigger, occurred_at)"
    )
    return {
        "added_columns": added_columns,
        "updated": int(updated or 0),
        "stages_updated": int(stages_updated or 0),
    }


def _migration_020_snapshot_change_values(connection: Connection) -> dict[str, list[str]]:
    """Keep bounded normalized before/after values for future snapshot changes (T-052)."""

    added_columns = _add_columns(
        connection,
        "job_snapshots",
        {
            "old_values_json": "JSON NOT NULL DEFAULT '{}'",
            "new_values_json": "JSON NOT NULL DEFAULT '{}'",
        },
    )
    return {"added_columns": added_columns}


def _migration_021_match_scores(connection: Connection) -> dict[str, list[str]]:
    """Add nullable, explicitly recomputed D-083 match results without backfilling."""

    added_columns = _add_columns(
        connection,
        "jobs",
        {
            "match_band": "VARCHAR(16)",
            "match_direction": "VARCHAR(32)",
            "match_score": "INTEGER",
            "match_reasons_json": "JSON",
            "match_rule_version": "VARCHAR(32)",
            "match_scored_at": "DATETIME",
        },
    )
    connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_jobs_match_band ON jobs (match_band)")
    return {"added_columns": added_columns}


def _migration_022_search_framework_v2_runs(connection: Connection) -> dict[str, Any]:
    """Rebuild only the parent, preserving IDs and child REFERENCES flow_runs.

    Called on a dedicated connection with foreign_keys OFF, under BEGIN IMMEDIATE.
    Never rename the old parent: SQLite would rewrite child foreign key targets.
    """
    sql = connection.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='flow_runs'"
    ).scalar_one()
    old_columns = _columns(connection, "flow_runs")
    new_columns = {"start_request_id", "start_request_hash", "execution_epoch", "executor_owner_id"}
    legacy = "uq_flow_runs_day_mode" in sql
    if legacy:
        if old_columns & new_columns:
            raise RuntimeError("unknown partial 022 flow_runs schema")
        old_count = connection.exec_driver_sql("SELECT count(*) FROM flow_runs").scalar_one()
        # Freeze 022's DDL rather than deriving it from a future ORM model.
        connection.exec_driver_sql(
            "CREATE TABLE flow_runs_v022 ("
            "id INTEGER PRIMARY KEY, flow VARCHAR(64) NOT NULL, site VARCHAR(32) NOT NULL, "
            "trigger VARCHAR(16) NOT NULL, mode VARCHAR(16) NOT NULL, local_date VARCHAR(10) NOT NULL, "
            "status VARCHAR(16) NOT NULL, current_task_run_id INTEGER, started_at DATETIME, "
            "ended_at DATETIME, stop_reason VARCHAR(32), stats_json JSON NOT NULL DEFAULT '{}', "
            "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "start_request_id VARCHAR(36), start_request_hash VARCHAR(64), "
            "execution_epoch INTEGER NOT NULL DEFAULT 0, executor_owner_id VARCHAR(64))"
        )
        columns = ",".join(f'"{column}"' for column in sorted(old_columns))
        connection.exec_driver_sql(
            f"INSERT INTO flow_runs_v022 ({columns}) SELECT {columns} FROM flow_runs"
        )
        connection.exec_driver_sql(
            "UPDATE task_runs SET status='superseded', ended_at=CURRENT_TIMESTAMP, "
            "stop_reason='legacy_snapshot_unavailable' WHERE "
            "status IN ('pending','running','waiting','paused','blocked') AND flow_run_id IN "
            "(SELECT id FROM flow_runs WHERE status IN ('pending','running','waiting','paused','blocked'))"
        )
        connection.exec_driver_sql(
            "UPDATE flow_runs_v022 SET status='superseded', ended_at=CURRENT_TIMESTAMP, "
            "stop_reason='legacy_snapshot_unavailable', current_task_run_id=NULL "
            "WHERE status IN ('pending','running','waiting','paused','blocked')"
        )
        connection.exec_driver_sql("DROP TABLE flow_runs")
        connection.exec_driver_sql("ALTER TABLE flow_runs_v022 RENAME TO flow_runs")
        if connection.exec_driver_sql("SELECT count(*) FROM flow_runs").scalar_one() != old_count:
            raise RuntimeError("022 flow row count changed")
    elif not new_columns <= old_columns:
        raise RuntimeError("unknown 022 flow_runs schema")
    for statement in (
        "CREATE INDEX IF NOT EXISTS ix_flow_runs_site ON flow_runs(site)",
        "CREATE INDEX IF NOT EXISTS ix_flow_runs_local_date ON flow_runs(local_date)",
        (
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_flow_runs_start_request ON flow_runs(start_request_id) "
            "WHERE start_request_id IS NOT NULL"
        ),
        (
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_flow_runs_site_open ON flow_runs(site) "
            "WHERE status IN ('pending','running','waiting','paused','blocked')"
        ),
    ):
        connection.exec_driver_sql(statement)
    if inspect(connection).has_table("search_runs"):
        _add_columns(
            connection,
            "search_runs",
            {
                "execution_epoch": "INTEGER",
                "task_attempt": "INTEGER",
            },
        )
    if connection.exec_driver_sql("PRAGMA foreign_key_check").all():
        raise RuntimeError("022 foreign key check failed")
    return {"legacy_rebuilt": legacy}


def _migrate_022(engine: Engine) -> bool:
    with engine.connect() as connection:
        previous_legacy_alter = connection.exec_driver_sql("PRAGMA legacy_alter_table").scalar_one()
        connection.commit()
        try:
            connection.exec_driver_sql("PRAGMA legacy_alter_table=ON")
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
            if connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() != 0:
                raise RuntimeError("022 requires foreign_keys OFF outside a transaction")
            connection.commit()
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            applied = connection.exec_driver_sql(
                "SELECT 1 FROM schema_version WHERE version=22"
            ).scalar_one_or_none()
            if not applied:
                _migration_022_search_framework_v2_runs(connection)
                connection.exec_driver_sql(
                    "INSERT INTO schema_version(version,name,applied_at) "
                    "VALUES (22,'search_framework_v2_runs',CURRENT_TIMESTAMP)"
                )
            # Repeated starts validate, but never reseal V2 runs or repair an
            # unknown partial schema by guessing. The version and DDL are atomic.
            required = {
                "start_request_id",
                "start_request_hash",
                "execution_epoch",
                "executor_owner_id",
            }
            indexes = {
                row[1]: row[2] for row in connection.exec_driver_sql("PRAGMA index_list(flow_runs)")
            }
            if (
                not required <= _columns(connection, "flow_runs")
                or indexes.get("uq_flow_runs_site_open") != 1
                or indexes.get("uq_flow_runs_start_request") != 1
            ):
                raise RuntimeError("022 version/schema mismatch")
            expected_indexes = {
                "uq_flow_runs_start_request": ("start_request_id", "start_request_id IS NOT NULL"),
                "uq_flow_runs_site_open": (
                    "site",
                    "status IN ('pending','running','waiting','paused','blocked')",
                ),
            }
            for name, (column, predicate) in expected_indexes.items():
                index_columns = [
                    row[2] for row in connection.exec_driver_sql(f"PRAGMA index_info({name})")
                ]
                index_sql = connection.execute(
                    text("SELECT sql FROM sqlite_master WHERE type='index' AND name=:name"),
                    {"name": name},
                ).scalar_one()
                actual_predicate = index_sql.split("WHERE", 1)[-1]
                if index_columns != [column] or "".join(actual_predicate.split()) != "".join(
                    predicate.split()
                ):
                    raise RuntimeError("022 index/schema mismatch")
            if any(
                set(item["column_names"]) == {"flow", "site", "local_date", "mode"}
                for item in inspect(connection).get_unique_constraints("flow_runs")
            ):
                raise RuntimeError("022 retains the retired date constraint")
            if inspect(connection).has_table("search_runs") and not {
                "execution_epoch",
                "task_attempt",
            } <= _columns(connection, "search_runs"):
                raise RuntimeError("022 search_runs schema mismatch")
            connection.commit()
            return not applied
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.exec_driver_sql(f"PRAGMA legacy_alter_table={int(previous_legacy_alter)}")
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            if connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() != 1:
                raise RuntimeError("022 could not restore foreign_keys")
            connection.commit()


MIGRATIONS: tuple[tuple[int, str, Callable[[Connection], dict[str, Any]]], ...] = (
    (1, "legacy_cleanup", _migration_001_legacy_cleanup),
    (2, "v2_schema", _migration_002_v2_schema),
    (3, "m3_passive_fixes", _migration_003_m3_passive_fixes),
    (4, "risk_guard", _migration_004_risk_guard),
    (5, "site_timezones", _migration_005_site_timezones),
    (6, "job51_unique_urls", _migration_006_job51_unique_urls),
    (7, "weekly_lifecycle", _migration_007_weekly_lifecycle),
    (8, "list_automation_activity", _migration_008_list_automation_activity),
    (9, "sprint_priority_rules", _migration_009_sprint_priority_rules),
    (10, "daily_plan_state", _migration_010_daily_plan_state),
    (11, "adaptive_jd_rate", _migration_011_adaptive_jd_rate),
    (12, "adaptive_rate_memory", _migration_012_adaptive_rate_memory),
    (13, "lifecycle_evidence", _migration_013_lifecycle_evidence),
    (14, "flow_runtime", _migration_014_flow_runtime),
    (15, "daily_jd_scope", _migration_015_daily_jd_scope),
    (16, "job_refresh_events", _migration_016_job_refresh_events),
    (17, "risk_event_classification", _migration_017_risk_event_classification),
    (18, "detail_automation_ramp", _migration_018_detail_automation_ramp),
    (19, "detail_trigger", _migration_019_detail_trigger),
    (20, "snapshot_change_values", _migration_020_snapshot_change_values),
    (21, "match_scores", _migration_021_match_scores),
)


def _create_views(connection: Connection) -> None:
    connection.exec_driver_sql(
        "CREATE VIEW IF NOT EXISTS jobs_display AS "
        "SELECT jobs.*, datetime(first_seen_at, 'localtime') AS first_seen_local, "
        "datetime(last_seen_at, 'localtime') AS last_seen_local FROM jobs"
    )
    connection.exec_driver_sql(
        "CREATE VIEW IF NOT EXISTS job_snapshots_display AS "
        "SELECT job_snapshots.*, datetime(captured_at, 'localtime') AS captured_at_local "
        "FROM job_snapshots"
    )


# Frozen 026 schema: never derive a historical migration from evolving ORM metadata.
_CLAIM_COLUMNS_026 = {
    "id": ("INTEGER", True),
    "claim_id": ("VARCHAR(36)", True),
    "site": ("VARCHAR(32)", True),
    "kind": ("VARCHAR(32)", True),
    "executor_owner_id": ("VARCHAR(36)", True),
    "execution_epoch": ("INTEGER", True),
    "candidate_policy": ("VARCHAR(40)", False),
    "status": ("VARCHAR(24)", True),
    "stop_reason": ("VARCHAR(64)", False),
    "flow_request_id": ("VARCHAR(36)", False),
    "request_hash": ("VARCHAR(64)", True),
    "expected_flow_run_id": ("INTEGER", False),
    "expected_flow_epoch": ("INTEGER", False),
    "confirmed_flow_run_id": ("INTEGER", False),
    "created_at": ("DATETIME", True),
    "updated_at": ("DATETIME", True),
    "revoked_at": ("DATETIME", False),
    "released_at": ("DATETIME", False),
}
_CLAIM_CHECK_026 = (
    "(kind = 'standalone_jd' AND candidate_policy = 'boss_standalone_v2') OR "
    "(kind = 'flow_start_intent' AND candidate_policy IS NULL)"
)
_CLAIM_CHECK_027 = (
    "(kind = 'standalone_jd' AND candidate_policy IS NOT NULL AND (candidate_policy = 'site_standalone_v2' OR "
    "(candidate_policy = 'boss_standalone_v2' AND site = 'boss'))) OR "
    "(kind = 'flow_start_intent' AND candidate_policy IS NULL)"
)
_CLAIM_DDL_026 = """CREATE TABLE IF NOT EXISTS site_execution_claims (
    id INTEGER NOT NULL, claim_id VARCHAR(36) NOT NULL, site VARCHAR(32) NOT NULL,
    kind VARCHAR(32) NOT NULL, executor_owner_id VARCHAR(36) NOT NULL,
    execution_epoch INTEGER NOT NULL, candidate_policy VARCHAR(40), status VARCHAR(24) NOT NULL,
    stop_reason VARCHAR(64), flow_request_id VARCHAR(36), request_hash VARCHAR(64) NOT NULL,
    expected_flow_run_id INTEGER, expected_flow_epoch INTEGER, confirmed_flow_run_id INTEGER,
    created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL, revoked_at DATETIME, released_at DATETIME,
    PRIMARY KEY (id), UNIQUE (claim_id),
    CONSTRAINT ck_execution_claim_epoch CHECK (execution_epoch >= 1),
    CONSTRAINT ck_execution_claim_kind CHECK ((kind = 'standalone_jd' AND candidate_policy = 'boss_standalone_v2') OR (kind = 'flow_start_intent' AND candidate_policy IS NULL)),
    FOREIGN KEY(confirmed_flow_run_id) REFERENCES flow_runs (id) ON DELETE SET NULL
)"""
_CLAIM_DDL_027 = """CREATE TABLE site_execution_claims_v027 (
    id INTEGER NOT NULL, claim_id VARCHAR(36) NOT NULL, site VARCHAR(32) NOT NULL,
    kind VARCHAR(32) NOT NULL, executor_owner_id VARCHAR(36) NOT NULL,
    execution_epoch INTEGER NOT NULL, candidate_policy VARCHAR(40), status VARCHAR(24) NOT NULL,
    stop_reason VARCHAR(64), flow_request_id VARCHAR(36), request_hash VARCHAR(64) NOT NULL,
    expected_flow_run_id INTEGER, expected_flow_epoch INTEGER, confirmed_flow_run_id INTEGER,
    created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL, revoked_at DATETIME, released_at DATETIME,
    PRIMARY KEY (id), UNIQUE (claim_id),
    CONSTRAINT ck_execution_claim_epoch CHECK (execution_epoch >= 1),
    CONSTRAINT ck_execution_claim_kind CHECK ((kind = 'standalone_jd' AND candidate_policy IS NOT NULL AND (candidate_policy = 'site_standalone_v2' OR (candidate_policy = 'boss_standalone_v2' AND site = 'boss'))) OR (kind = 'flow_start_intent' AND candidate_policy IS NULL)),
    FOREIGN KEY(confirmed_flow_run_id) REFERENCES flow_runs (id) ON DELETE SET NULL
)"""
_CLAIM_INDEXES = (
    (
        "uq_execution_claim_site_open",
        "site",
        True,
        "status IN ('flow_pending','jd_starting','jd_running','jd_waiting','revoking')",
    ),
    ("uq_execution_claim_flow_request", "flow_request_id", True, "flow_request_id IS NOT NULL"),
    ("ix_execution_claim_site_created", "site,created_at,id", False, None),
)


def _claim_schema_version(connection: Connection) -> int:
    """Accept exactly known schemas, never repair an unknown CHECK/FK/index."""
    inspector = inspect(connection)
    if not inspector.has_table("site_execution_claims"):
        raise RuntimeError("027 missing claim table")
    columns = inspector.get_columns("site_execution_claims")
    if (
        {c["name"]: (str(c["type"]), not c["nullable"]) for c in columns} != _CLAIM_COLUMNS_026
        or inspector.get_pk_constraint("site_execution_claims")["constrained_columns"] != ["id"]
        or [u["column_names"] for u in inspector.get_unique_constraints("site_execution_claims")]
        != [["claim_id"]]
    ):
        raise RuntimeError("027 column/unique schema mismatch")
    checks = {
        c["name"]: "".join(c["sqltext"].split())
        for c in inspector.get_check_constraints("site_execution_claims")
    }
    for version, predicate in ((26, _CLAIM_CHECK_026), (27, _CLAIM_CHECK_027)):
        if checks == {
            "ck_execution_claim_epoch": "execution_epoch>=1",
            "ck_execution_claim_kind": "".join(predicate.split()),
        }:
            break
    else:
        raise RuntimeError("027 CHECK schema mismatch")
    foreign_keys = connection.exec_driver_sql(
        "PRAGMA foreign_key_list(site_execution_claims)"
    ).all()
    if len(foreign_keys) != 1 or foreign_keys[0][2:7] != (
        "flow_runs",
        "confirmed_flow_run_id",
        "id",
        "NO ACTION",
        "SET NULL",
    ):
        raise RuntimeError("027 claim foreign key mismatch")
    for name, columns, unique, predicate in _CLAIM_INDEXES:
        flags = next(
            (
                r
                for r in connection.exec_driver_sql("PRAGMA index_list(site_execution_claims)")
                if r[1] == name
            ),
            None,
        )
        sql = connection.execute(
            text("SELECT sql FROM sqlite_master WHERE type='index' AND name=:name"), {"name": name}
        ).scalar_one_or_none()
        actual_predicate = sql.split("WHERE", 1)[1] if sql and "WHERE" in sql else ""
        if (
            not flags
            or bool(flags[2]) != unique
            or bool(flags[4]) != bool(predicate)
            or [r[2] for r in connection.exec_driver_sql(f"PRAGMA index_info({name})")]
            != columns.split(",")
            or "".join(actual_predicate.split()) != "".join((predicate or "").split())
        ):
            raise RuntimeError("027 index schema mismatch")
    if not any(
        r[2:5] == ("site_execution_claims", "execution_claim_id", "claim_id")
        for r in connection.exec_driver_sql("PRAGMA foreign_key_list(risk_permits)")
    ):
        raise RuntimeError("027 permit foreign key mismatch")
    if connection.exec_driver_sql("PRAGMA foreign_key_check").all():
        raise RuntimeError("027 foreign key check failed")
    return version


def _migrate_027(engine: Engine) -> bool:
    # Dedicated connection; toggles must happen outside the explicit transaction.
    with engine.connect() as connection:
        previous_legacy_alter = connection.exec_driver_sql("PRAGMA legacy_alter_table").scalar_one()
        connection.commit()
        try:
            connection.exec_driver_sql("PRAGMA legacy_alter_table=ON")
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
            if connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() != 0:
                raise RuntimeError("027 requires foreign_keys OFF outside a transaction")
            connection.commit()
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            applied = bool(
                connection.exec_driver_sql("SELECT 1 FROM schema_version WHERE version=27").first()
            )
            version = _claim_schema_version(connection)
            if applied and version != 27:
                raise RuntimeError("027 version/schema mismatch")
            if version == 26:
                count = connection.exec_driver_sql(
                    "SELECT count(*) FROM site_execution_claims"
                ).scalar_one()
                connection.exec_driver_sql(_CLAIM_DDL_027)
                columns = ",".join(_CLAIM_COLUMNS_026)
                connection.exec_driver_sql(
                    f"INSERT INTO site_execution_claims_v027 ({columns}) SELECT {columns} FROM site_execution_claims"
                )
                if (
                    connection.exec_driver_sql(
                        "SELECT count(*) FROM site_execution_claims_v027"
                    ).scalar_one()
                    != count
                ):
                    raise RuntimeError("027 claim row count changed")
                # Never rename the old parent: child REFERENCES must keep its name.
                connection.exec_driver_sql("DROP TABLE site_execution_claims")
                connection.exec_driver_sql(
                    "ALTER TABLE site_execution_claims_v027 RENAME TO site_execution_claims"
                )
                for name, columns, unique, predicate in _CLAIM_INDEXES:
                    connection.exec_driver_sql(
                        f"CREATE {'UNIQUE ' if unique else ''}INDEX {name} ON site_execution_claims({columns})"
                        + (f" WHERE {predicate}" if predicate else "")
                    )
            if _claim_schema_version(connection) != 27:
                raise RuntimeError("027 final schema mismatch")
            if not applied:
                connection.exec_driver_sql(
                    "INSERT INTO schema_version(version,name,applied_at) VALUES (27,'three_site_execution_claim_policy',CURRENT_TIMESTAMP)"
                )
            connection.commit()
            return not applied
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.exec_driver_sql(f"PRAGMA legacy_alter_table={int(previous_legacy_alter)}")
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            connection.commit()


def _migration_026(connection: Connection, *, validate_only: bool = False) -> None:
    # claim_id has a table-level UNIQUE constraint: SQLite FK targets may not
    # refer to a partial unique index. Create the target before either ALTER.
    if validate_only:
        inspector = inspect(connection)
        required = {
            "site_execution_claims": set(_CLAIM_COLUMNS_026),
            "risk_permits": {
                "execution_claim_id",
                "execution_epoch",
                "executor_owner_id",
                "candidate_policy",
                "source_job_id",
                "detail_path",
                "navigation_authorized_at",
            },
            "interaction_events": {"risk_permit_id"},
        }
        for table, columns in required.items():
            if not inspector.has_table(table) or not columns <= _columns(connection, table):
                raise RuntimeError("026 version/schema mismatch")
    else:
        connection.exec_driver_sql(_CLAIM_DDL_026)
    inspector = inspect(connection)
    claim_columns = {c["name"]: c for c in inspector.get_columns("site_execution_claims")}
    if claim_columns.get("claim_id", {}).get("nullable", True) or not any(
        c["column_names"] == ["claim_id"]
        for c in inspector.get_unique_constraints("site_execution_claims")
    ):
        raise RuntimeError("026 claim_id requires table-level UNIQUE NOT NULL")
    if not validate_only:
        _add_columns(
            connection,
            "risk_permits",
            {
                "execution_claim_id": "VARCHAR(36) REFERENCES site_execution_claims(claim_id)",
                "execution_epoch": "INTEGER",
                "executor_owner_id": "VARCHAR(36)",
                "candidate_policy": "VARCHAR(40)",
                "source_job_id": "VARCHAR(128)",
                "detail_path": "TEXT",
                "navigation_authorized_at": "DATETIME",
            },
        )
        _add_columns(
            connection,
            "interaction_events",
            {"risk_permit_id": "VARCHAR(36) REFERENCES risk_permits(id)"},
        )
    indexes = (
        ("ix_risk_permits_claim_status", "risk_permits", "execution_claim_id,status", False, None),
        (
            "ix_risk_permits_source_status_reserved",
            "risk_permits",
            "source,status,reserved_at",
            False,
            None,
        ),
        (
            "uq_interaction_detail_permit",
            "interaction_events",
            "risk_permit_id",
            True,
            "risk_permit_id IS NOT NULL",
        ),
        (
            "uq_execution_claim_site_open",
            "site_execution_claims",
            "site",
            True,
            "status IN ('flow_pending','jd_starting','jd_running','jd_waiting','revoking')",
        ),
        (
            "uq_execution_claim_flow_request",
            "site_execution_claims",
            "flow_request_id",
            True,
            "flow_request_id IS NOT NULL",
        ),
        (
            "ix_execution_claim_site_created",
            "site_execution_claims",
            "site,created_at,id",
            False,
            None,
        ),
    )
    for name, table, columns, unique, predicate in indexes:
        if validate_only and not any(
            row[1] == name for row in connection.exec_driver_sql(f"PRAGMA index_list({table})")
        ):
            raise RuntimeError("026 index/schema mismatch")
        if not validate_only:
            connection.exec_driver_sql(
                f"CREATE {'UNIQUE ' if unique else ''}INDEX IF NOT EXISTS {name} "
                f"ON {table}({columns})" + (f" WHERE {predicate}" if predicate else "")
            )
        actual = [row[2] for row in connection.exec_driver_sql(f"PRAGMA index_info({name})")]
        flags = next(
            row
            for row in connection.exec_driver_sql(f"PRAGMA index_list({table})")
            if row[1] == name
        )
        sql = connection.execute(
            text("SELECT sql FROM sqlite_master WHERE name=:name"), {"name": name}
        ).scalar_one()
        actual_predicate = sql.split("WHERE", 1)[1] if "WHERE" in sql else None
        if (
            actual != columns.split(",")
            or bool(flags[2]) != unique
            or bool(flags[4]) != bool(predicate)
            or "".join((actual_predicate or "").split()) != "".join((predicate or "").split())
        ):
            raise RuntimeError("026 index/schema mismatch")
    for table, column, target, referred in (
        ("risk_permits", "execution_claim_id", "site_execution_claims", "claim_id"),
        ("interaction_events", "risk_permit_id", "risk_permits", "id"),
    ):
        if not any(
            row[2:5] == (target, column, referred)
            for row in connection.exec_driver_sql(f"PRAGMA foreign_key_list({table})")
        ):
            raise RuntimeError("026 foreign key/schema mismatch")
    types = {c["name"]: str(c["type"]) for c in inspect(connection).get_columns("risk_permits")}
    expected = {
        "execution_claim_id": "VARCHAR(36)",
        "execution_epoch": "INTEGER",
        "executor_owner_id": "VARCHAR(36)",
        "candidate_policy": "VARCHAR(40)",
        "source_job_id": "VARCHAR(128)",
        "detail_path": "TEXT",
        "navigation_authorized_at": "DATETIME",
    }
    if any(types.get(name) != kind for name, kind in expected.items()):
        raise RuntimeError("026 column/schema mismatch")
    if connection.exec_driver_sql("PRAGMA foreign_key_check").all():
        raise RuntimeError("026 foreign key check failed")


def migrate_schema(engine: Engine) -> None:
    """Apply each numbered SQLite migration once without discarding local data."""

    if engine.dialect.name != "sqlite":
        return

    applied_now: list[int] = []
    migration_stats: dict[str, dict[str, Any]] = {}
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE IF NOT EXISTS schema_version ("
            "version INTEGER PRIMARY KEY, name VARCHAR(100) NOT NULL, "
            "applied_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        applied = {
            row[0] for row in connection.exec_driver_sql("SELECT version FROM schema_version").all()
        }
        for version, name, migration in MIGRATIONS:
            if version in applied:
                continue
            migration_stats[name] = migration(connection)
            connection.execute(
                text(
                    "INSERT INTO schema_version (version, name, applied_at) "
                    "VALUES (:version, :name, CURRENT_TIMESTAMP)"
                ),
                {"version": version, "name": name},
            )
            applied_now.append(version)
        _create_views(connection)

    if _migrate_022(engine):
        applied_now.append(22)
    # 022 rebuilds tables outside the common transaction; 023 must follow it.
    with engine.begin() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        if not connection.exec_driver_sql(
            "SELECT 1 FROM schema_version WHERE version = 23"
        ).first():
            if inspect(connection).has_table("raw_responses"):
                connection.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS ix_raw_responses_source_path_received_at "
                    "ON raw_responses(source, url_path, received_at)"
                )
            connection.exec_driver_sql(
                "INSERT INTO schema_version(version, name, applied_at) VALUES (23, 'listing_response_index', CURRENT_TIMESTAMP)"
            )
            applied_now.append(23)
    # Additive 024; application rollback keeps these compatible indexes in place.
    with engine.begin() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        if not connection.exec_driver_sql(
            "SELECT 1 FROM schema_version WHERE version = 24"
        ).first():
            for name, table, columns in (
                (
                    "ix_search_observations_seen_run_job",
                    "search_observations",
                    "seen_at, run_id, job_id",
                ),
                (
                    "ix_raw_responses_endpoint_received_source",
                    "raw_responses",
                    "endpoint_key, received_at, source",
                ),
                ("ix_jobs_source_first_seen", "jobs", "source, first_seen_at"),
            ):
                inspector = inspect(connection)
                if inspector.has_table(table) and set(columns.split(", ")) <= {
                    column["name"] for column in inspector.get_columns(table)
                }:
                    connection.exec_driver_sql(
                        f"CREATE INDEX IF NOT EXISTS {name} ON {table}({columns})"
                    )
            connection.exec_driver_sql(
                "INSERT INTO schema_version(version, name, applied_at) VALUES (24, 'performance_covering_indexes', CURRENT_TIMESTAMP)"
            )
            applied_now.append(24)
    # 025 owns its transaction; DDL and version roll back together on mismatch.
    with engine.begin() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        name = "ix_interaction_events_source_type_origin_occurred"
        if not connection.exec_driver_sql(
            "SELECT 1 FROM schema_version WHERE version = 25"
        ).first():
            connection.exec_driver_sql(
                f"CREATE INDEX IF NOT EXISTS {name} "
                "ON interaction_events(source, event_type, origin, occurred_at)"
            )
            connection.exec_driver_sql(
                "INSERT INTO schema_version(version, name, applied_at) "
                "VALUES (25, 'interaction_activity_covering_index', CURRENT_TIMESTAMP)"
            )
            applied_now.append(25)
        columns = [row[2] for row in connection.exec_driver_sql(f"PRAGMA index_info({name})")]
        index = connection.exec_driver_sql("PRAGMA index_list(interaction_events)").all()
        if columns != ["source", "event_type", "origin", "occurred_at"] or not any(
            row[1] == name and row[2] == 0 and row[4] == 0 for row in index
        ):
            raise RuntimeError("025 index/schema mismatch")
    with engine.begin() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        applied_026 = bool(
            connection.exec_driver_sql("SELECT 1 FROM schema_version WHERE version=26").first()
        )
        _migration_026(connection, validate_only=applied_026)
        if not applied_026:
            connection.exec_driver_sql(
                "INSERT INTO schema_version(version,name,applied_at) VALUES (26,'site_execution_claims',CURRENT_TIMESTAMP)"
            )
            applied_now.append(26)
    if _migrate_027(engine):
        applied_now.append(27)
    logger.info(
        "schema.migrated",
        extra={"applied_versions": applied_now, "migration_stats": migration_stats},
    )
