"""Authoritative current-attempt evidence; observation totals never prove depth."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.job import FlowRun, Job, ResultBatch, SearchObservation, SearchRun, TaskRun
from app.schemas import CaptureInput
from app.services.detail_quality import has_usable_detail
from app.services.search_capture_log import rejected
from app.services.search_execution import (
    TASK_TERMINAL,
    execution_task,
    is_v2,
    tasks_for,
)
from app.services.search_execution_models import (
    ExecutionConflict,
    JdCounts,
    ListCheckpoint,
    Metrics,
    Progress,
    RunStats,
    TaskEvent,
)
from app.services.search_models import digest
from app.sources.config import site_config
from app.sources.types import ParsedCapture, ParsedJob


def capture_task(session: Session, capture: CaptureInput) -> TaskRun | None:
    """Never attach stale/ambiguous captures to the current execution."""
    task = session.get(TaskRun, capture.task_run_id) if capture.task_run_id else None
    flow = session.get(FlowRun, task.flow_run_id) if task else None
    active = bool(
        flow
        and task
        and flow.status in {"running", "waiting"}
        and task.status in {"running", "waiting"}
        and flow.current_task_run_id == task.id
        and flow.execution_epoch == capture.execution_epoch
        and (task.checkpoint_json or {}).get("progress", {}).get("attempt") == capture.task_attempt
    )
    if flow is None or capture.flow_run_id != flow.id:
        if capture.flow_run_id is not None:
            rejected(capture.source, "run_binding", ["flow_run_id"], active=active)
        return None
    if not is_v2(flow) or task.site != capture.source or task.kind != "list":
        if is_v2(flow):
            rejected(capture.source, "task_scope", ["source", "kind"], active=active)
        return None
    try:
        execution_task(
            session,
            flow,
            task.id,
            capture.execution_epoch,
            str(capture.executor_owner_id),
            capture.task_attempt,
        )
    except ExecutionConflict:
        rejected(capture.source, "execution_binding", ["execution_tuple"], active=active)
        return None
    cp = ListCheckpoint.model_validate(task.checkpoint_json)
    if cp.progress.page_load_id not in {None, capture.page_load_id}:
        rejected(capture.source, "document_binding", ["page_load_id"], active=active)
        return None
    from app.services.search_capture_contract import matches_contract

    mismatches: list[str] = []
    if not matches_contract(capture, cp.plan, mismatches):
        rejected(capture.source, "request_contract", mismatches, active=active)
        return None
    return task


def _rebound_progress(session, task, run, capture, progress, page) -> Progress:
    """Rebind only an adjacent, authorized replacement of one valid first page."""
    from app.services.search_filters import normalized_filters

    old = session.get(SearchRun, progress.search_run_id) if progress.search_run_id else None
    if (
        old is None
        or old.id == run.id
        or page != 0
        or run.batch_count != 1
        or old.status != "superseded"
        or old.stop_reason != "restarted_same_context"
        or old.batch_count != 1
        or progress.valid_prefix_pages != 1
        or progress.valid_prefix_items != old.raw_item_count
    ):
        return progress
    identity = (
        task.site,
        task.id,
        capture.execution_epoch,
        capture.task_attempt,
        capture.page_load_id,
    )

    def binding(item):
        return (
            item.source,
            item.task_run_id,
            item.execution_epoch,
            item.task_attempt,
            item.page_load_id,
        )

    if (
        binding(old) != identity
        or binding(run) != identity
        or progress.page_load_id != capture.page_load_id
        or old.term != run.term
        or old.city_code != run.city_code
        or normalized_filters(task.site, old.filters_json)
        != normalized_filters(task.site, run.filters_json)
    ):
        return progress
    previous_id = session.scalar(
        select(SearchRun.id)
        .where(
            SearchRun.source == run.source,
            SearchRun.page_load_id == run.page_load_id,
            SearchRun.id < run.id,
        )
        .order_by(SearchRun.id.desc())
        .limit(1)
    )
    if previous_id != old.id:
        return progress
    return Progress(
        attempt=progress.attempt,
        page_load_id=progress.page_load_id,
        search_run_id=run.id,
        last_event_seq=progress.last_event_seq,
    )


def observe(
    session: Session, task: TaskRun, run: SearchRun, capture: CaptureInput, parsed: ParsedCapture
) -> None:
    cp = ListCheckpoint.model_validate(task.checkpoint_json)
    p = cp.progress
    config = site_config(task.site)
    params = capture.sanitized_params
    page_value = params.get(config.page_number_param)
    page = (
        int(page_value) - config.page_index_base
        if isinstance(page_value, str) and page_value.isdigit()
        else None
    )
    item_count = (
        session.scalar(
            select(func.count(SearchObservation.id)).where(
                SearchObservation.run_id == run.id,
                SearchObservation.batch_seq == run.batch_count,
            )
        )
        or 0
    )
    if item_count == len(parsed.items) and not parsed.failures:
        p = _rebound_progress(session, task, run, capture, p, page)
    ranks = [item.platform_rank for item in parsed.items if isinstance(item, ParsedJob)]
    expected_page = p.valid_prefix_pages
    # Only an explicit zero total proves an empty unnumbered first page.
    empty_first = (
        expected_page == 0
        and run.batch_count == 1
        and not parsed.items
        and not parsed.failures
        and (parsed.total_count == 0 or parsed.res_count == 0)
    )
    ordered = (
        page == expected_page
        if page is not None
        else empty_first
        or bool(ranks)
        and all(rank == p.valid_prefix_items + index + 1 for index, rank in enumerate(ranks))
    )
    totals = [v for v in (run.res_count, run.total_count) if v is not None]
    data = p.model_dump(by_alias=False)
    # Rejected runs cannot contribute even partial total/filter evidence.
    if p.search_run_id in {None, run.id}:
        data.update(
            {
                "page_load_id": capture.page_load_id,
                "search_run_id": p.search_run_id or run.id,
                "platform_total": max(totals) if totals else None,
                "filter_applied": True,
                "observed_unique_jobs": run.unique_job_count,
            }
        )
    valid = (
        ordered
        and p.search_run_id in {None, run.id}
        and item_count == len(parsed.items)
        and not parsed.failures
    )
    if valid:
        data["valid_prefix_pages"] = p.valid_prefix_pages + 1
        data["valid_prefix_items"] = p.valid_prefix_items + len(parsed.items)
    task.checkpoint_json = ListCheckpoint(
        **{
            **cp.model_dump(by_alias=False),
            "progress": Progress(**data),
        }
    ).model_dump(mode="json")
    flow = session.get(FlowRun, task.flow_run_id)
    if valid:
        from app.services.search_listing_pacing import clean_observation

        clean_observation(
            flow, cp.progress.valid_prefix_pages, data["valid_prefix_pages"], datetime.now(UTC)
        )
    from app.services.listing_budget import pause_for_listing_cap
    from app.services.search_settlement import settle_list

    if not pause_for_listing_cap(session, flow.site) and valid:
        settle_list(session, flow, task)
    refresh_facts(session, flow)


def refresh_facts(session: Session, flow: FlowRun, *, observed_scope=None, pending=None) -> None:
    """Explicit mutation path only; GET never invokes this function."""
    session.flush()
    from app.services.search_events import enforce_invariants

    enforce_invariants(session, flow)
    stats = RunStats.model_validate(flow.stats_json)
    tasks = tasks_for(session, flow)
    lists = [task for task in tasks if task.kind == "list"]
    from app.services.search_coverage import root_facts

    roots = root_facts(tasks, flow)
    for root in roots:
        if root["task"].status == "expanded":
            root["task"].checkpoint_json = (
                root["checkpoint"]
                .model_copy(
                    update={
                        "coverage": root["coverage"],
                        "issues": tuple(root["issues"]),
                    }
                )
                .model_dump(mode="json")
            )
    # Three grouped relations, independent of the number of completed tasks.
    task_ids = select(TaskRun.id).where(TaskRun.flow_run_id == flow.id, TaskRun.kind == "list")

    def aggregate(model, expression):
        return dict(
            session.execute(
                select(SearchRun.task_run_id, expression)
                .select_from(SearchRun)
                .join(model, model.run_id == SearchRun.id)
                .where(SearchRun.task_run_id.in_(task_ids))
                .group_by(SearchRun.task_run_id)
            ).all()
        )

    pages = aggregate(ResultBatch, func.count(ResultBatch.id))
    counts = aggregate(SearchObservation, func.count(func.distinct(SearchObservation.job_id)))
    new = dict(
        session.execute(
            select(SearchRun.task_run_id, func.sum(SearchRun.new_job_count))
            .where(SearchRun.task_run_id.in_(task_ids))
            .group_by(SearchRun.task_run_id)
        ).all()
    )
    for task in lists:
        task.pages, task.jobs, task.new_jobs = (
            pages.get(task.id, 0),
            counts.get(task.id, 0),
            new.get(task.id, 0) or 0,
        )
    runs = select(SearchRun.id).where(SearchRun.task_run_id.in_(task_ids))
    jobs = select(SearchObservation.job_id).where(SearchObservation.run_id.in_(runs)).distinct()
    observed_jobs = dict(
        session.execute(
            select(
                Job.id,
                func.job_hunter_has_usable_detail(Job.description),
            ).where(Job.id.in_(jobs))
        ).all()
    )
    # Scalar projection must retain the same unflushed identity-map semantics.
    for job in session.identity_map.values():
        if isinstance(job, Job) and job.id in observed_jobs:
            observed_jobs[job.id] = has_usable_detail(job.description)
    observed = len(observed_jobs)
    existing_ids = {job_id for job_id, usable in observed_jobs.items() if usable}
    existing = len(existing_ids)
    ended = all(task.status in TASK_TERMINAL for task in lists)
    coverage = (
        "complete"
        if all(root["coverage"] == "complete" for root in roots)
        else ("partial" if any(root["coverage"] == "partial" for root in roots) else "unproven")
    )
    from app.services.search_jd import pending_ids

    queue_ids = pending_ids(session, flow, observed=observed_scope) if pending is None else pending
    missing_ids = observed_jobs.keys() - existing_ids
    pending = len(queue_ids & missing_ids)
    metrics = Metrics(
        list_state="ended" if ended else "paused" if flow.status == "paused" else "running",
        regular_satisfied=None
        if stats.snapshot.scope == "full"
        else all(root["satisfied"] for root in roots),
        coverage=coverage,
        issues=tuple(issue for root in roots for issue in root["issues"]),
        jd=JdCounts(
            observed=observed,
            existing=existing,
            missing=observed - existing,
            pending=pending,
            carry_pending=len(queue_ids - observed_jobs.keys()),
            unknown_reason=observed - existing - pending,
            as_of=datetime.now(UTC),
        ),
        safety=stats.metrics.safety,
    )
    flow.stats_json = RunStats(
        **{
            **stats.model_dump(by_alias=False),
            "metrics": metrics,
        }
    ).model_dump(mode="json")


def update(session: Session, flow: FlowRun, task_id: int, event: TaskEvent) -> None:
    from app.services.search_execution import check_admission
    from app.services.search_settlement import pause_settled_filter, settle_list, settled_event

    receipt = f"task-event:{task_id}:{digest(event.model_dump(mode='json'))}"
    if pause_settled_filter(session, flow, task_id, event) or settled_event(
        flow, task_id, event, receipt
    ):
        return
    task = execution_task(
        session, flow, task_id, event.execution_epoch, str(event.executor_owner_id), event.attempt
    )
    from app.services.listing_budget import pause_for_listing_cap

    if pause_for_listing_cap(session, flow.site):
        return
    check_admission(session, flow.site)
    if task.kind != "list":
        from app.services.search_jd import update_jd

        update_jd(session, flow, task, event, receipt)
        refresh_facts(session, flow)
        return
    cp = ListCheckpoint.model_validate(task.checkpoint_json)
    p = cp.progress
    if p.page_load_id not in {None, event.page_load_id}:
        raise ExecutionConflict("pageLoadId does not match current attempt")
    if event.event_seq == p.last_event_seq:
        return
    if event.event_seq < p.last_event_seq:
        raise ExecutionConflict("stale event sequence")
    # Blocking operational signals must win even if final evidence arrived first.
    if event.event == "failed":
        from app.services.search_events import operational_event

        operational_event(session, flow, task, cp, event, receipt)
    elif settle_list(session, flow, task):
        pass
    elif event.event in {"waiting", "progress"}:
        from app.services.search_events import operational_event

        operational_event(session, flow, task, cp, event, receipt)
    elif event.event == "depth_reached":
        if RunStats.model_validate(flow.stats_json).snapshot.scope != "regular":
            raise ExecutionConflict("full scope cannot stop at a DOM item count")
        # DOM cards are not API evidence. Explicit resume starts a new attempt;
        # never drive the same stopped engine back into an immediate restart.
        from app.services.search_execution import pause_run

        pause_run(session, flow, "evidence_not_reached", datetime.now(UTC))
    elif event.event == "natural_end":
        from app.services.search_settlement import end_unproven

        end_unproven(session, flow, task)
    refresh_facts(session, flow)
