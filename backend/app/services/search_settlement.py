"""One evidence verdict for capture ingestion and client events; no DOM counts."""

from datetime import UTC, datetime
from math import ceil

from app.models.job import SearchRun
from app.services.search_execution import activate, check_admission, execution_task
from app.services.search_execution_models import ExecutionConflict, Issue, ListCheckpoint, RunStats
from app.services.search_models import digest
from app.sources.config import platform_items


def tuple_receipt(task_id, epoch, owner, attempt, page_load_id):
    return "list-settled:" + digest([task_id, epoch, owner, attempt, page_load_id])


def settled_event(flow, task_id, event, receipt):
    stats = RunStats.model_validate(flow.stats_json)
    key = tuple_receipt(
        task_id,
        event.execution_epoch,
        str(event.executor_owner_id),
        event.attempt,
        event.page_load_id,
    )
    known = receipt in stats.settlements or (
        key in stats.settlements
        and event.event in {"progress", "natural_end", "depth_reached", "waiting"}
    )
    # A receipt never authorizes a paused/replaced epoch or a foreign owner.
    authorized = (
        flow.status in {"running", "waiting"}
        and flow.execution_epoch == event.execution_epoch
        and flow.executor_owner_id == str(event.executor_owner_id)
    ) or (flow.status == "completed" and flow.execution_epoch == event.execution_epoch + 1)
    return known and authorized


def pause_settled_filter(session, flow, task_id, event):
    key = tuple_receipt(
        task_id,
        event.execution_epoch,
        str(event.executor_owner_id),
        event.attempt,
        event.page_load_id,
    )
    if (
        event.event != "failed"
        or event.reason
        not in {
            "filter_not_applied",
            "filter_mismatch",
            "filter_invariant",
        }
        or key not in RunStats.model_validate(flow.stats_json).settlements
        or flow.status not in {"running", "waiting"}
        or flow.execution_epoch != event.execution_epoch
        or flow.executor_owner_id != str(event.executor_owner_id)
    ):
        return False
    from app.services.search_execution import pause_run

    # A filter-lost signal must still brake the same execution epoch after a
    # last capture settled its task. It never authorizes a different epoch.
    pause_run(session, flow, "filter_invariant", datetime.now(UTC))
    return True


def finish(session, flow, task, coverage, reason, issues=()):
    cp = ListCheckpoint.model_validate(task.checkpoint_json)
    now = datetime.now(UTC)
    key = tuple_receipt(
        task.id,
        flow.execution_epoch,
        flow.executor_owner_id,
        cp.progress.attempt,
        cp.progress.page_load_id,
    )
    stats = RunStats.model_validate(flow.stats_json)
    flow.stats_json = stats.model_copy(
        update={
            "settlements": {**stats.settlements, key: now},
        }
    ).model_dump(mode="json")
    task.checkpoint_json = cp.model_copy(
        update={
            "coverage": coverage,
            "issues": (*cp.issues, *issues),
            "progress": cp.progress.model_copy(update={"stop_reason": reason}),
        }
    ).model_dump(mode="json")
    task.status = "completed"
    task.stop_reason = reason
    task.ended_at = task.updated_at = flow.updated_at = now
    session.flush()
    activate(session, flow, now)


def evidence_run(session, flow, task, cp):
    p = cp.progress
    run = session.get(SearchRun, p.search_run_id) if p.search_run_id else None
    if (
        not run
        or run.task_run_id != task.id
        or run.execution_epoch != flow.execution_epoch
        or run.task_attempt != p.attempt
        or run.status == "blocked"
        or not p.valid_prefix_pages
        or p.filter_applied is not True
        or p.valid_prefix_items != run.raw_item_count
        or p.valid_prefix_pages != run.batch_count
    ):
        return None
    return run


def settle_list(session, flow, task):
    from app.services.listing_budget import pause_for_listing_cap

    if pause_for_listing_cap(session, flow.site):
        return False
    cp = ListCheckpoint.model_validate(task.checkpoint_json)
    p = cp.progress
    try:
        execution_task(
            session, flow, task.id, flow.execution_epoch, flow.executor_owner_id, p.attempt
        )
        check_admission(session, flow.site)
    except ExecutionConflict:
        return False
    run = evidence_run(session, flow, task, cp)
    if run is None:
        return False
    from app.services.search_coverage import boss_cap_window, decide_split

    if decide_split(session, flow, task):
        # Split/truncation has already written its status. Store the old tuple
        # before activating a child; late callbacks can only synchronize it.
        key = tuple_receipt(
            task.id, flow.execution_epoch, flow.executor_owner_id, p.attempt, p.page_load_id
        )
        stats = RunStats.model_validate(flow.stats_json)
        now = datetime.now(UTC)
        flow.stats_json = stats.model_copy(
            update={
                "settlements": {**stats.settlements, key: now},
            }
        ).model_dump(mode="json")
        session.flush()
        activate(session, flow, now)
        return True
    positions = platform_items(task.site, p.valid_prefix_pages, p.valid_prefix_items)
    complete = (
        run.stop_reason == "platform_end"
        and run.status == "complete"
        and p.platform_total is not None
        and p.platform_total <= positions
        and not run.truncated
        and not (
            cp.plan.segment_limit and max(positions, p.platform_total) >= cp.plan.segment_limit
        )
    )
    limits = [
        min(
            r.requested_depth.items if r.requested_depth.kind == "items" else float("inf"),
            ceil(r.take_ratio * p.platform_total) if p.platform_total is not None else float("inf"),
        )
        for r in cp.plan.direction_requirements
    ]
    depth_met = p.valid_prefix_items >= max(limits)
    if complete:
        finish(session, flow, task, "complete", "natural_end")
    elif (
        run.status == "complete"
        and run.stop_reason == "platform_end"
        and boss_cap_window(task, cp, RunStats.model_validate(flow.stats_json))
    ):
        issues = (
            ()
            if any(i.task_id == task.id and i.code == "platform_cap" for i in cp.issues)
            else (Issue(task_id=task.id, code="platform_cap"),)
        )
        finish(session, flow, task, "partial", "platform_end", issues)
    elif RunStats.model_validate(flow.stats_json).snapshot.scope == "regular" and depth_met:
        finish(session, flow, task, "partial", "depth_reached")
    else:
        return False
    return True


def end_unproven(session, flow, task):
    cp = ListCheckpoint.model_validate(task.checkpoint_json)
    run = evidence_run(session, flow, task, cp)
    if (
        run is None
        or cp.progress.platform_total is not None
        or run.stop_reason not in {"platform_end", "no_new"}
    ):
        raise ExecutionConflict("natural endpoint has not been proved")
    finish(
        session,
        flow,
        task,
        "unproven",
        "natural_end",
        (
            Issue(task_id=task.id, code="unknown_total"),
            Issue(task_id=task.id, code="natural_end_unproven"),
        ),
    )
