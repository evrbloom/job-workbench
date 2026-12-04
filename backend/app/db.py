from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.offline_safety import require_database_path


class Base(DeclarativeBase):
    pass


def default_database_path() -> Path:
    return require_database_path()


def database_url() -> str:
    configured_path = os.getenv("JOB_HUNTER_DB_PATH")
    path = Path(configured_path).expanduser() if configured_path else default_database_path()
    path = require_database_path(path)
    return f"sqlite:///{path}"


def create_database_engine(url: str | None = None) -> Engine:
    resolved_url = url or database_url()
    parsed = make_url(resolved_url)
    if parsed.drivername != "sqlite" or parsed.query or not parsed.database:
        raise PermissionError("Only the isolated synthetic SQLite database is allowed")
    require_database_path(parsed.database)
    connect_args = {"check_same_thread": False} if resolved_url.startswith("sqlite") else {}
    engine = create_engine(
        resolved_url,
        connect_args=connect_args,
        json_serializer=lambda value: json.dumps(value, ensure_ascii=False),
        json_deserializer=json.loads,
    )

    if resolved_url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def set_sqlite_pragmas(dbapi_connection, _connection_record) -> None:  # type: ignore[no-untyped-def]
            from app.services.detail_quality import has_usable_detail

            dbapi_connection.create_function(
                "job_hunter_has_usable_detail",
                1,
                has_usable_detail,
                deterministic=True,
            )
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_session() -> Iterator[Session]:
    # Replaced by create_app so each app instance owns its engine and test database.
    raise RuntimeError("Database session dependency was not configured")
