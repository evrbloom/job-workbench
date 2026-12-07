"""Only new, invented inputs; execute through scripts/offline_check.py."""

from __future__ import annotations

import os
import shutil
import socket
import sqlite3
import sys
from pathlib import Path

from app.offline_safety import require_database_path

# Direct pytest invocation must fail before app.main or any default DB exists.
require_database_path()

ROOT = Path(__file__).resolve().parents[1]
TEST_CASES = (
    "test_environment_and_config",
    "test_invalid_config_is_rejected",
    "test_api_migration_and_idempotence",
    "test_database_boundary",
    "test_network_boundary",
    "test_file_boundary",
    "test_process_boundary",
    "test_import_origins",
)


def rejected(call, exception=PermissionError):
    try:
        call()
    except exception as error:
        return str(error)
    raise AssertionError(f"Expected {exception.__name__}")


def test_environment_and_config(run_dir, database):
    assert "app.main" not in sys.modules
    assert not database.exists()
    assert os.environ["JOB_HUNTER_DB_PATH"] == str(database)
    assert os.environ["JOB_HUNTER_DEV_RECORD"] == "0"
    assert Path(os.environ["JOB_HUNTER_LOG_FILE"]).parent == run_dir
    assert "DATABASE_URL" not in os.environ
    from app.config_bundle import load_config_bundle
    from app.services.job_rules import load_rules

    bundle = load_config_bundle()
    assert bundle.config_dir.resolve() == ROOT / "backend/config"
    assert len(bundle.raw) == 8
    assert all(not s["automation_enabled"] for s in bundle.resolved_sites.values())
    assert load_rules()["rule_version"] == "demo-s1-v1"
    return {"bundle_files": 8, "separate_rules": True, "pre_import_database_absent": True}


def test_invalid_config_is_rejected(run_dir, database):
    from app.config_bundle import load_config_bundle

    cases = [
        (
            "unknown_key",
            "profile.toml",
            lambda s: s.replace("version = 2", "version = 2\nunexpected = true"),
            "unknown configuration key",
        ),
        (
            "guardrail",
            "policy_templates.toml",
            lambda s: s.replace(
                "action_min_interval_seconds = 60", "action_min_interval_seconds = 1"
            ),
            "safety minimum",
        ),
        (
            "baseline",
            "guardrails.toml",
            lambda s: s.replace("baseline = 20", "baseline = 19", 1),
            "baseline is immutable",
        ),
        (
            "readme_ref",
            "README.md",
            lambda s: s.replace("#directions", "#missing_reference"),
            "path does not exist",
        ),
        (
            "missing_ref",
            "sites.toml",
            lambda s: s.replace('scope = "demo"', 'scope = "missing"'),
            "missing policy template",
        ),
    ]
    checked = []
    for name, file, mutate, message in cases:
        config = run_dir / name
        shutil.copytree(ROOT / "backend/config", config)
        p = config / file
        p.write_text(mutate(p.read_text()))
        error = rejected(
            lambda config=config: load_config_bundle(
                config, decisions_path=ROOT / "docs/decisions.md"
            ),
            ValueError,
        )
        assert message in error, error
        checked.append(name)
    error = rejected(
        lambda: load_config_bundle(decisions_path=run_dir / "absent-decisions.md"),
        FileNotFoundError,
    )
    decision = run_dir / "missing-decision.md"
    decision.write_text("No decisions recorded.\n")
    error = rejected(lambda: load_config_bundle(decisions_path=decision), ValueError)
    assert "decision is not recorded" in error
    return {"rejected": checked + ["missing_decisions_file", "missing_decision_record"]}


def test_api_migration_and_idempotence(run_dir, database):
    from app.main import app
    from app.models.job import Job
    from app.schema_migrations import _migration_017_risk_event_classification, migrate_schema
    from fastapi.testclient import TestClient
    from sqlalchemy import func, select, text

    def assert_zero_business_rows(session):
        tables = list(
            session.scalars(
                text(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table' AND name != 'schema_version' "
                    "AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )
            )
        )
        assert "risk_events" in tables, tables
        non_empty = {
            table: session.scalar(text(f'SELECT count(*) FROM "{table}"')) for table in tables
        }
        non_empty = {table: count for table, count in non_empty.items() if count}
        assert non_empty == {}, non_empty
        assert session.scalar(text("SELECT count(*) FROM risk_events")) == 0
        assert session.scalar(text("SELECT count(*) FROM risk_events WHERE origin='imported'")) == 0
        return len(tables)

    # This factory was built by the real create_app/create_session_factory.
    factory = app.state.session_factory
    assert factory.kw["autoflush"] is False
    assert factory.kw["expire_on_commit"] is False
    payload = {
        "jobs": [
            {
                "source": "boss",
                "sourceJobId": "synthetic-s1-001",
                "url": "https://jobs.example/positions/synthetic-s1-001",
                "title": "软件工程师",
                "company": "纸星合成软件示例公司",
                "city": "杭州",
                "salaryText": "12-18K",
                "capturedAt": "2026-01-01T00:00:00Z",
                "description": "此岗位完全虚构，用于离线展示。维护示例数据服务和数据库。",
                "responsibilities": "设计离线软件模块。\n维护数据库结构与示例文档。",
                "requirements": "理解基础编程与数据库事务，能够编写清晰的技术说明。",
            }
        ]
    }
    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200 and health.json() == {"status": "ok"}
        with factory() as session:
            versions = list(
                session.scalars(text("SELECT version FROM schema_version ORDER BY version"))
            )
            assert versions == list(range(1, 28)), versions
            business_table_count = assert_zero_business_rows(session)
        # Preserve published migrations and prove they can run again unchanged.
        migrate_schema(factory.kw["bind"])
        with factory() as session:
            assert_zero_business_rows(session)
        # Verify generic 017 classification backfill on pure synthetic rows in a rolled-back
        # transaction (single-DB audit boundary forbids opening a second SQLite connection).
        with factory.kw["bind"].connect() as conn:
            tx = conn.begin()
            try:
                conn.execute(
                    text(
                        "INSERT INTO risk_events "
                        "(id, source, kind, level, origin, occurred_at, detail_json, context_json, classification) "
                        "VALUES (:id, 'boss', :kind, :level, 'detected', '2099-01-01 00:00:00', '{}', '{}', NULL)"
                    ),
                    [
                        {"id": 101, "kind": "verification", "level": 1},
                        {"id": 102, "kind": "forced_logout", "level": 3},
                        {"id": 103, "kind": "list_automation_started", "level": 0},
                    ],
                )
                stats_017 = _migration_017_risk_event_classification(conn)
                assert stats_017["classified_existing"] == 3, stats_017
                classified = dict(
                    conn.execute(
                        text(
                            "SELECT id, classification FROM risk_events WHERE id IN (101, 102, 103)"
                        )
                    ).all()
                )
                assert classified == {
                    101: "confirmed_risk",
                    102: "confirmed_risk",
                    103: "benign",
                }, classified
                assert (
                    conn.scalar(
                        text("SELECT count(*) FROM risk_events WHERE classification = 'pending'")
                    )
                    == 0
                )
            finally:
                tx.rollback()
        with factory() as session:
            assert_zero_business_rows(session)
        first = client.post("/api/jobs/batch", json=payload)
        assert first.status_code == 200, first.text
        assert first.json() == {
            "received": 1,
            "created": 1,
            "updated": 0,
            "unchanged": 0,
            "total": 1,
        }, first.text
        second = client.post("/api/jobs/batch", json=payload)
        assert second.status_code == 200, second.text
        assert second.json() == {
            "received": 1,
            "created": 0,
            "updated": 0,
            "unchanged": 1,
            "total": 1,
        }, second.text
        with factory() as session:
            assert session.scalar(select(func.count()).select_from(Job)) == 1
            job = session.scalar(select(Job))
            assert job.match_band == "H", job.match_reasons_json
            assert job.rule_version == "demo-s1-v1"
        assert not any("dev-captures" in getattr(r, "path", "") for r in app.routes)
    return {
        "health": 200,
        "migration_versions": versions,
        "zero_seed_business_tables": business_table_count,
        "synthetic_017_classification_verified": True,
        "first": first.json(),
        "repeat": second.json(),
        "entities": 1,
        "match_band": "H",
    }


def test_database_boundary(run_dir, database):
    from app.db import create_database_engine

    outside = run_dir.parent / "outside.sqlite3"
    attempts = [
        f"sqlite:///{outside}",
        "sqlite:///relative.db",
        "sqlite:///:memory:",
        "sqlite:///file:outside.db?uri=true",
        "postgresql://offline.invalid/example",
        f"sqlite:///{database}?mode=ro",
    ]
    for url in attempts:
        rejected(lambda url=url: create_database_engine(url))
    link = run_dir / "linked.sqlite3"
    rejected(lambda: link.symlink_to(outside))
    link.symlink_to(run_dir / "other.sqlite3")
    rejected(lambda: create_database_engine(f"sqlite:///{link}"))
    rejected(lambda: sqlite3.connect(outside))
    old = os.environ["JOB_HUNTER_DB_PATH"]
    try:
        os.environ["JOB_HUNTER_DB_PATH"] = str(outside)
        rejected(create_database_engine)
    finally:
        os.environ["JOB_HUNTER_DB_PATH"] = old
    assert not outside.exists()
    return {
        "rejected_urls": len(attempts),
        "symlink": "rejected",
        "raw_sqlite": "rejected",
        "changed_environment": "rejected",
    }


def test_network_boundary(run_dir, database):
    checked = []
    for address in [("203.0.113.1", 443), ("127.0.0.1", 8765)]:
        with socket.socket() as s:
            rejected(lambda address=address: s.connect(address))
        checked.append("tcp_external" if address[0] != "127.0.0.1" else "tcp_loopback")
    rejected(lambda: socket.getaddrinfo("network.example", 443))
    with socket.socket(type=socket.SOCK_DGRAM) as s:
        rejected(lambda: s.sendto(b"synthetic", ("203.0.113.1", 443)))
    with socket.socket() as s:
        rejected(lambda: s.bind(("127.0.0.1", 0)))
    return {"blocked_before_network_syscall": checked + ["dns", "udp", "listener"]}


def test_file_boundary(run_dir, database):
    outside = run_dir.parent / "outside.log"
    rejected(lambda: outside.write_text("synthetic"))
    rejected(lambda: (ROOT.parent / "unapproved-config.toml").read_text())
    source_main = ROOT.parent / "external-project/backend/app/main.py"
    rejected(source_main.read_text)
    assert not outside.exists()
    return {
        "outside_read": "rejected",
        "outside_write": "rejected",
        "source_application_read": "rejected",
    }


def test_process_boundary(run_dir, database):
    import subprocess

    rejected(lambda: subprocess.run([sys.executable, "-c", "pass"], check=True))
    return {"child_process_before_launch": "rejected"}


def test_import_origins(run_dir, database):
    assert "app.main" in sys.modules
    checked = 0
    for name, module in list(sys.modules.items()):
        if name == "app" or name.startswith("app."):
            file = getattr(module, "__file__", None)
            assert file and Path(file).resolve().is_relative_to(ROOT / "backend/app"), name
            checked += 1
    assert "app.api.dev_captures" not in sys.modules
    return {"local_application_modules": checked, "source_application_imports": 0}
