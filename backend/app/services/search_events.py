"""Operational events before/after the first capture, with bounded retry/fuses."""

from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.models.job import FlowRun
from app.services.search_execution import TASK_TERMINAL, activate, tasks_for
from app.services.search_execution_models import Issue, RunStats


def fail_invariant(session: Session, flow: FlowRun, reason: str, now: datetime) -> None:
    flow.status = "failed"
    flow.stop_reason = f"invariant:{reason}"
    flow.execution_epoch += 1
    flow.executor_owner_id = flow.current_task_run_id = None
    flow.ended_at = flow.updated_at = now
    for task in tasks_for(session, flow):
        if task.status not in TASK_TERMINAL:
            task.status = "failed"
            task.stop_reason = flow.stop_reason
            task.ended_at = task.updated_at = now


def enforce_invariants(session: Session, flow: FlowRun) -> None:
    tasks = tasks_for(session, flow)
    current = next((t for t in tasks if t.id == flow.current_task_run_id), None)
    active = [t for t in tasks if t.status in {"running", "waiting", "paused"}]
    reason = None
    if flow.status in {"pending", "running", "waiting", "paused"}:
        if current is None or current.status in TASK_TERMINAL:
            reason = "invalid_current_task"
        elif len(active) != 1 or active[0].id != current.id:
            reason = "concurrent_tasks"
    elif flow.current_task_run_id is not None or active:
        reason = "terminal_execution_binding"
    if reason:
        fail_invariant(session, flow, reason, datetime.now(UTC))


def fail_or_retry_list(session, flow, task, cp, reason, receipt, now):
    from app.services.search_settlement import tuple_receipt

    p = cp.progress
    key = tuple_receipt(
        task.id, flow.execution_epoch, flow.executor_owner_id, p.attempt, p.page_load_id
    )
    stats = RunStats.model_validate(flow.stats_json)
    flow.stats_json = stats.model_copy(
        update={
            "settlements": {**stats.settlements, receipt: now, key: now},
        }
    ).model_dump(mode="json")
    updates = {"retry_count": cp.retry_count + 1}
    if cp.retry_count < 1:
        task.checkpoint_json = cp.model_copy(update=updates).model_dump(mode="json")
    else:
        updates.update(
            coverage="partial", issues=(*cp.issues, Issue(task_id=task.id, code="failed"))
        )
        task.checkpoint_json = cp.model_copy(update=updates).model_dump(mode="json")
        task.status, task.stop_reason, task.ended_at = "failed", reason or "retry_exhausted", now
    task.updated_at = flow.updated_at = now
    session.flush()
    activate(session, flow, now)


def operational_event(session, flow, task, cp, event, receipt):
    now = datetime.now(UTC)
    if event.event == "failed" and event.reason in {
        "filter_not_applied",
        "filter_mismatch",
        "filter_invariant",
    }:
        from app.services.search_execution import pause_run

        pause_run(session, flow, "filter_invariant", now)
        return
    p = cp.progress.model_copy(
        update={
            "page_load_id": event.page_load_id,
            "last_event_seq": event.event_seq,
            "stop_reason": event.reason,
        }
    )
    updates = {"progress": p}
    progress = (cp.progress.valid_prefix_pages, cp.progress.valid_prefix_items, task.jd_count)
    if event.event == "progress":
        count = cp.activation_count + 1 if cp.activation_progress == progress else 1
        updates.update(activation_count=count, activation_progress=progress)
        if count >= 3:
            cp = cp.model_copy(update=updates)
            cp = cp.model_copy(
                update={"progress": p.model_copy(update={"stop_reason": "task_no_progress"})}
            )
            fail_or_retry_list(session, flow, task, cp, "task_no_progress", receipt, now)
            return
    if event.event == "failed":
        fail_or_retry_list(
            session, flow, task, cp.model_copy(update=updates), event.reason, receipt, now
        )
        return
    task.checkpoint_json = cp.model_copy(update=updates).model_dump(mode="json")
    task.status = flow.status = "waiting" if event.event == "waiting" else "running"
    task.updated_at = flow.updated_at = now
