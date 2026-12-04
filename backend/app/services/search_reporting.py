"""Scope guards for legacy primary-city reports and frozen V2 projections."""

from app.models.job import SearchRun
from app.services.scope import scope_service
from app.services.search_execution_models import ListCheckpoint
from app.sources.config import site_config


def primary_scope(run: SearchRun) -> bool:
    config = site_config(run.source)
    scope = scope_service.scope(run.source)
    if run.city_code != scope.cities[scope.primary_city].code:
        return False
    allowed = {config.experience_param, *config.search_static_params}
    return not (set(run.filters_json or {}) - allowed)


def frozen_requirements(task):
    if task and (task.checkpoint_json or {}).get("schemaVersion") == 2:
        return ListCheckpoint.model_validate(task.checkpoint_json).plan.direction_requirements
    return None
