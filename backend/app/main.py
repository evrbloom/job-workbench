from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from time import perf_counter
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session

from app.api.activity import router as activity_router
from app.api.captures import router as captures_router
from app.api.config import router as config_router
from app.api.dashboard import router as dashboard_router
from app.api.flows import router as flows_router
from app.api.jd_executions import router as jd_executions_router
from app.api.jobs import router as jobs_router
from app.api.lifecycle import router as lifecycle_router
from app.api.risk import router as risk_router
from app.config_bundle import config_bundle
from app.db import Base, create_database_engine, create_session_factory, get_session
from app.logging_config import configure_logging
from app.offline_safety import require_database_path
from app.schema_migrations import migrate_schema

QUIET_READ_PATHS = {
    "/health",
    "/api/jobs/detail-status",
    "/api/jobs/page",
    "/api/activity/today",
    "/api/risk/state",
    "/api/flows/current",
}


def create_app(database_url: str | None = None) -> FastAPI:
    require_database_path()  # Reject direct imports before any logging/DB side effects.
    config_bundle()  # Fail closed before opening the database or serving requests.
    logger = configure_logging().getChild("api")
    engine = create_database_engine(database_url)
    session_factory = create_session_factory(engine)
    safe_database_url = engine.url.render_as_string(hide_password=True)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        logger.info("backend.starting", extra={"database": safe_database_url})
        # 026 owns creation of the FK target and its dependent ALTERs in one
        # IMMEDIATE transaction, including when upgrading an existing database.
        Base.metadata.create_all(
            engine,
            tables=[
                table
                for table in Base.metadata.sorted_tables
                if table.name != "site_execution_claims"
            ],
        )
        migrate_schema(engine)
        logger.info("database.ready", extra={"database": safe_database_url})
        yield
        logger.info("backend.stopping")
        engine.dispose()

    application = FastAPI(
        title="Job Hunter API",
        version="0.1.0",
        lifespan=lifespan,
    )
    application.state.session_factory = session_factory

    @application.middleware("http")
    async def log_request(request: Request, call_next):  # type: ignore[no-untyped-def]
        request_id = request.headers.get("x-request-id") or uuid4().hex[:12]
        started_at = perf_counter()
        request_details = {
            "request_id": request_id,
            "method": request.method,
            "path": request.url.path,
        }
        quiet = request.method == "GET" and request.url.path in QUIET_READ_PATHS
        request_log = logger.debug if quiet else logger.info
        request_log("request.started", extra=request_details)
        try:
            response = await call_next(request)
        except Exception:
            logger.exception(
                "request.failed",
                extra={
                    **request_details,
                    "duration_ms": round((perf_counter() - started_at) * 1000, 2),
                },
            )
            raise

        duration_ms = (perf_counter() - started_at) * 1000
        response.headers["X-Request-ID"] = request_id
        completed_log = logger.info
        if quiet:
            if response.status_code >= 400 or duration_ms >= 500:
                completed_log = logger.warning
            elif 200 <= response.status_code < 300:
                completed_log = logger.debug
        completed_log(
            "request.completed",
            extra={
                **request_details,
                "status": response.status_code,
                "duration_ms": round(duration_ms, 2),
            },
        )
        return response

    def session_dependency() -> Iterator[Session]:
        with session_factory() as session:
            yield session

    application.dependency_overrides[get_session] = session_dependency
    application.add_middleware(
        CORSMiddleware,
        allow_origin_regex=(
            r"^(chrome-extension://[a-z]+|http://localhost(?::\d+)?|"
            r"http://127\.0\.0\.1(?::\d+)?)$"
        ),
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type"],
        expose_headers=["X-Request-ID"],
    )
    application.include_router(jobs_router)
    application.include_router(activity_router)
    application.include_router(captures_router)
    application.include_router(config_router)
    application.include_router(risk_router)
    application.include_router(lifecycle_router)
    application.include_router(flows_router)
    application.include_router(jd_executions_router)
    application.include_router(dashboard_router)

    @application.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return application


app = create_app()
