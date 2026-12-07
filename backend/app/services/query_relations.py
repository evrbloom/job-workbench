"""Read-only SQLite relations: history size never increases SQL bind counts.

JSON payload size is linear in metadata/IDs. MATERIALIZED metadata relations are
expanded once, then drive indexed observation lookups (never per-row JSON scans).
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from sqlalchemy import Integer, String, cast, func, select

from app.models.job import FlowRun, SearchRun, TaskRun


def json_relation(rows, columns, name):
    entries = func.json_each(json.dumps(list(rows), ensure_ascii=False)).table_valued("value")
    return (
        select(
            *[
                cast(func.json_extract(entries.c.value, f"$[{index}]"), kind).label(label)
                for index, (label, kind) in enumerate(columns)
            ]
        )
        .cte(name)
        .prefix_with("MATERIALIZED")
    )


def ids(values):
    """One bind, including empty collections; suitable for IN (SELECT ...)."""
    entries = func.json_each(json.dumps(list(values), ensure_ascii=False)).table_valued("value")
    return select(cast(entries.c.value, Integer))


def strings(values):
    entries = func.json_each(json.dumps(list(values), ensure_ascii=False)).table_valued("value")
    return select(cast(entries.c.value, String))


def run_metadata(session, source=None):
    """Decode each task checkpoint once, independent of observation/run fanout."""
    run_query = select(SearchRun)
    task_ids = select(SearchRun.task_run_id)
    if source:
        task_ids = task_ids.where(SearchRun.source == source)
        run_query = run_query.where(SearchRun.source == source)
    task_query = (
        select(TaskRun, FlowRun.flow)
        .outerjoin(FlowRun, FlowRun.id == TaskRun.flow_run_id)
        .where(TaskRun.id.in_(task_ids))
    )
    tasks = {task.id: (task, flow) for task, flow in session.execute(task_query)}
    return [(run, *tasks.get(run.task_run_id, (None, None))) for run in session.scalars(run_query)]


def scalar_jobs(session, statement, columns, *, detail=False):
    """Preserve ORM identity-map overrides without transferring bulk JD text.

    Projected rows expose the same policy fields as Job. Only dirty/loaded
    objects override database values, as with a normal ORM SELECT (no flush).
    """
    from app.models.job import Job

    projected = list(columns)
    if detail:
        projected.append(func.job_hunter_has_usable_detail(Job.description).label("usable_detail"))
    loaded = {
        key[1][0]: job
        for key, job in session.identity_map.items()
        if isinstance(job, Job) and key[2] is None
    }
    for row in session.execute(statement.with_only_columns(*projected)):
        yield loaded.get(row.id) or SimpleNamespace(**row._mapping)
