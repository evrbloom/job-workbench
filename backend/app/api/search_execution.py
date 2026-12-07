"""Typed V2 projection and transaction boundary shared by the Flow router."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, TypeVar

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.config_bundle import config_bundle
from app.models.job import FlowRun
from app.services.risk import project_risk_state
from app.services.search_estimate import estimate_plan
from app.services.search_execution import current_run, tasks_for
from app.services.search_execution_models import ExecutionConflict, RunStats
from app.services.search_execution_views import PreviewResult, StatusResult
from app.services.search_models import Selection
from app.services.search_planner import compile_selection
from app.sources.config import site_config

T = TypeVar("T")


def command(session: Session, work: Callable[[], T]) -> T:
    for retry in range(3):
        try:
            session.execute(text("BEGIN IMMEDIATE"))
            result = work()
            session.commit()
            return result
        except OperationalError as error:
            session.rollback()
            if "locked" in str(error).lower() and retry < 2:
                continue
            raise HTTPException(409, "execution transaction busy; retry same command") from error
        except (ExecutionConflict, IntegrityError) as error:
            session.rollback()
            raise HTTPException(
                409,
                str(error) if isinstance(error, ExecutionConflict) else "concurrent run changed",
            ) from error
        except ValueError as error:
            session.rollback()
            raise HTTPException(422, str(error)) from error
    raise AssertionError("unreachable")


def preview(session: Session, selection: Selection) -> dict[str, Any]:
    plan = compile_selection(selection)
    return PreviewResult.model_validate(
        {
            "selection": {
                "source": plan.source,
                "cities": plan.cities,
                "directions": plan.directions,
                "preset": plan.preset,
            },
            "planDigest": plan.plan_digest,
            "requirementsCount": plan.requirements_count,
            "rootTaskCount": len(plan.roots),
            "mergedCount": plan.requirements_count - len(plan.roots),
            "roots": [root.model_dump(mode="json") for root in plan.roots],
            "estimate": estimate_plan(session, plan).model_dump(mode="json"),
            "warnings": [],
        }
    ).model_dump(mode="json")


def status(session: Session, source: str, flow: FlowRun | None = None) -> dict[str, Any]:
    flow = flow or current_run(session, source)
    config = site_config(source)
    bundle = config_bundle()
    site_scope = bundle.site_scope(source)
    cities = site_scope.cities
    default_city = (
        site_scope.primary_city if site_scope.primary_city in cities else next(iter(cities), None)
    )
    profile = bundle.raw["profile.toml"]
    state = project_risk_state(session, source)

    def local(value: datetime | None) -> datetime | None:
        return (
            (value.replace(tzinfo=UTC) if value.tzinfo is None else value).astimezone()
            if value
            else None
        )

    flow_json = None
    tasks = []
    if flow:
        RunStats.model_validate(flow.stats_json)
        flow_json = {
            "id": flow.id,
            "name": flow.flow,
            "site": flow.site,
            "preset": flow.mode,
            "scope": flow.stats_json["snapshot"]["scope"],
            "localDate": flow.local_date,
            "status": flow.status,
            "executionEpoch": flow.execution_epoch,
            "executorOwnerId": flow.executor_owner_id,
            "currentTaskId": flow.current_task_run_id,
            "startedAt": local(flow.started_at),
            "endedAt": local(flow.ended_at),
            "pauseReason": flow.stop_reason,
            "stats": flow.stats_json,
        }
        tasks = [
            {
                "id": task.id,
                "flowRunId": task.flow_run_id,
                "site": task.site,
                "kind": task.kind,
                "term": task.term,
                "filters": task.filters_json,
                "status": task.status,
                "pages": task.pages,
                "jobs": task.jobs,
                "newJobs": task.new_jobs,
                "jdCount": task.jd_count,
                "stopReason": task.stop_reason,
                "checkpoint": task.checkpoint_json,
            }
            for task in tasks_for(session, flow)
        ]
    return StatusResult.model_validate(
        {
            "selectionOptions": {
                "cities": [{"key": key, "label": city.label} for key, city in cities.items()],
                "directions": [
                    {"key": key, "label": profile["directions"][key]["label"]}
                    for key in profile["direction_order"]
                ],
                "defaultCities": [default_city] if default_city else [],
                "defaultDirections": profile["direction_order"],
            },
            "apiVersion": 2,
            "executionClaim": state.execution_claim,
            "detailLockedUntil": state.locked_until.astimezone() if state.locked_until else None,
            "source": source,
            "automationEnabled": config.automation_enabled,
            "confirmationRequired": state.confirmation_required,
            "pendingEventId": state.pending_event_id,
            "listingLockedUntil": state.listing_locked_until.astimezone()
            if state.listing_locked_until
            else None,
            "listingBudget": state.listing_budget,
            "actionPolicy": {
                "minIntervalSeconds": config.action_min_interval_seconds,
                "maxPerMinute": config.action_max_per_minute,
                "maxPerHour": config.action_max_per_hour,
                "termSwitchSeconds": config.term_switch_seconds,
                "maxNavigationsPer10min": config.max_navigations_per_10min,
            },
            "flow": flow_json,
            "tasks": tasks,
        }
    ).model_dump(mode="json")
