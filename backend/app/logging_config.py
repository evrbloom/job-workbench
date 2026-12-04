from __future__ import annotations

import json
import logging
import os
import re
import sys
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from typing import Any, get_args

from app.sources.types import SiteSource

LOGGER_NAME = "job_hunter"

_STANDARD_LOG_RECORD_FIELDS = {
    "args",
    "asctime",
    "created",
    "exc_info",
    "exc_text",
    "filename",
    "funcName",
    "levelname",
    "levelno",
    "lineno",
    "module",
    "msecs",
    "message",
    "msg",
    "name",
    "pathname",
    "process",
    "processName",
    "relativeCreated",
    "stack_info",
    "thread",
    "threadName",
    "taskName",
}


class JsonFormatter(logging.Formatter):
    """One-line JSON logs that are easy to paste into an issue or chat."""

    def format(self, record: logging.LogRecord) -> str:
        local_time = datetime.fromtimestamp(record.created).astimezone()
        payload: dict[str, Any] = {
            "timestamp": local_time.isoformat(),
            "timestamp_utc": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "timezone": local_time.tzname(),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }
        payload.update(
            {
                key: value
                for key, value in record.__dict__.items()
                if key not in _STANDARD_LOG_RECORD_FIELDS and not key.startswith("_")
            }
        )
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


# Disk logging deliberately accepts only static metadata. Console behavior stays
# compatible; untrusted extras/messages/exceptions never reach this formatter.
_SAFE_EVENTS = frozenset(
    {
        "backend.starting",
        "backend.stopping",
        "database.ready",
        "schema.migrated",
        "request.started",
        "request.completed",
        "request.failed",
        "capture.detail_trigger",
        "capture.execution_rejected",
        "capture.ingest_completed",
        "capture.late_ignored",
        "capture.parse_failed",
        "development.capture_route_enabled",
        "match_score.failed",
        "match_score.recomputed",
        "upsert.city_unlisted",
        "upsert.completed",
        "upsert.failed",
        "upsert.location_unknown",
        "upsert.salary_missing",
        "upsert.started",
    }
)
_SAFE_PATHS = {
    "/health",
    "/api/captures",
    "/api/activity/automation",
    "/api/activity/today",
    "/api/flows/start",
    "/api/flows/preview",
    "/api/flows/current",
    "/api/flows/history",
    "/api/risk/state",
    "/api/jobs/jd-pending",
    "/api/config",
    "/api/jd-executions/start",
    "/api/risk/permit",
    "/api/flows/start-intents",
    "/api/flows/start-intents/cancel",
    "/api/activity/detail-failure",
}
_NUMERIC_FIELDS = {
    "status",
    "duration_ms",
    "count",
    "received",
    "parsed",
    "duplicates",
    "failed",
    "queued",
    "sent",
    "remaining",
    "page",
    "captured",
    "flow_run_id",
    "task_run_id",
    "execution_epoch",
    "task_attempt",
    "event_seq",
    "batch_count",
    "item_count",
}


def safe_path(value: object) -> str:
    path = value.split("?", 1)[0] if isinstance(value, str) else ""
    if path in _SAFE_PATHS:
        return path
    if re.fullmatch(r"/api/flows/\d+(?:/(?:pause|resume|listing-admission)|/tasks/\d+)?", path):
        return re.sub(r"/\d+", "/{id}", path)
    uuid = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    for pattern in (
        rf"/api/jd-executions/{uuid}(?:/(?:candidates|authority|permits|activate|wait|wake|revoke|release))?",
        rf"/api/risk/permits/{uuid}/(?:authorize-navigation|cancel)",
        rf"/api/flows/start-intents/{uuid}",
    ):
        if re.fullmatch(pattern, path):
            return re.sub(uuid, "{id}", path)
    return "unknown"


class SafeFileFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        local = datetime.fromtimestamp(record.created).astimezone()
        message = record.msg if isinstance(record.msg, str) else ""
        payload = {
            "timestamp": local.isoformat(),
            "timezone": local.tzname(),
            "level": logging.getLevelName(record.levelno)
            if record.levelno in {10, 20, 30, 40, 50}
            else "UNKNOWN",
            "logger": "uvicorn.error" if record.name == "uvicorn.error" else LOGGER_NAME,
            "event": message
            if message in _SAFE_EVENTS
            else "uvicorn.lifecycle"
            if record.name == "uvicorn.error"
            else "log.metadata",
        }
        for key in _NUMERIC_FIELDS:
            value = getattr(record, key, None)
            if type(value) in {int, float} and 0 <= value <= 1_000_000_000_000:
                payload[key] = value
        if hasattr(record, "path"):
            payload["path"] = safe_path(record.path)
        if getattr(record, "method", None) in {"GET", "POST", "PUT", "DELETE", "OPTIONS"}:
            payload["method"] = record.method
        if getattr(record, "source", None) in get_args(SiteSource):
            payload["source"] = record.source
        if record.exc_info:
            # Exception *type* is sufficient for diagnosis; no messages, SQL or tracebacks.
            name = record.exc_info[0].__name__
            payload["exception_type"] = (
                name
                if name
                in {
                    "RuntimeError",
                    "ValueError",
                    "TypeError",
                    "OSError",
                    "OperationalError",
                    "IntegrityError",
                }
                else "Exception"
            )
        return json.dumps(payload, ensure_ascii=False, allow_nan=False)


class SafeRotatingFileHandler(RotatingFileHandler):
    def _open(self):
        fd = os.open(
            self.baseFilename, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600
        )
        try:
            os.fchmod(fd, 0o600)
            return os.fdopen(fd, self.mode, encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise

    def handleError(self, record):
        # logging's default error handler prints the failing record/traceback.
        sys.stderr.write("JobHunter log.write_failed\n")


def configure_file_logging(logger: logging.Logger, level: int) -> None:
    path = os.getenv("JOB_HUNTER_LOG_FILE")
    resolved = os.path.abspath(path) if path else None
    uvicorn = logging.getLogger("uvicorn.error")
    for handler in list(logger.handlers):
        if isinstance(handler, SafeRotatingFileHandler) and handler.baseFilename != resolved:
            logger.removeHandler(handler)
            uvicorn.removeHandler(handler)
            handler.close()
    if not resolved:
        return
    handler = next((h for h in logger.handlers if isinstance(h, SafeRotatingFileHandler)), None)
    if handler is None:
        try:
            handler = SafeRotatingFileHandler(
                resolved, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
            )
        except OSError:
            sys.stderr.write("JobHunter log.setup_failed\n")
            raise RuntimeError("JobHunter log.setup_failed") from None
        handler.setFormatter(SafeFileFormatter())
        logger.addHandler(handler)
    if handler not in uvicorn.handlers:
        uvicorn.addHandler(handler)
    handler.setLevel(level)


def configure_logging() -> logging.Logger:
    level_name = os.getenv("JOB_HUNTER_LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(level)
    logger.propagate = False

    if not any(getattr(handler, "job_hunter_handler", False) for handler in logger.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonFormatter())
        handler.job_hunter_handler = True  # type: ignore[attr-defined]
        logger.addHandler(handler)

    configure_file_logging(logger, level)
    for handler in logger.handlers:
        handler.setLevel(level)
    return logger
