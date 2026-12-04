"""Current-run split decisions and coverage trees; reports never schedule work."""

from datetime import UTC, datetime
from math import ceil

from sqlalchemy.orm import Session

from app.models.job import FlowRun, SearchRun, TaskRun
from app.services.search_execution_models import Issue, ListCheckpoint, RunStats
from app.services.search_planner import build_task
from app.sources.config import platform_items, site_config
from app.sources.coverage_policy import boss_cap_window


def decide_split(session: Session, flow: FlowRun, task: TaskRun) -> bool:
    """Split capped parents early; capped leaves still traverse allowed pages."""
    cp = ListCheckpoint.model_validate(task.checkpoint_json)
    p = cp.progress
    cap = cp.plan.segment_limit
    if (
        not cap
        or not p.valid_prefix_pages
        or max(
            p.platform_total or 0,
            platform_items(task.site, p.valid_prefix_pages, p.valid_prefix_items),
        )
        < cap
    ):
        return False
    stats = RunStats.model_validate(flow.stats_json)
    # Finite regular requirements stop at their target. BOSS regular never splits.
    effective_goal = max(
        min(
            r.requested_depth.items if r.requested_depth.kind == "items" else float("inf"),
            ceil(r.take_ratio * p.platform_total) if p.platform_total is not None else float("inf"),
        )
        for r in cp.plan.direction_requirements
    )
    if stats.snapshot.scope == "regular" and (
        cp.plan.target.kind != "unbounded"
        or effective_goal < cap
        or stats.snapshot.protocol.split_mode == "none"
        or site_config(task.site).split_scope == "census"
    ):
        return False
    options = (
        [
            option
            for option in stats.snapshot.protocol.split_options
            if option.refines
            and option.dimension not in cp.plan.split_path
            and option.param not in cp.plan.identity.filters
        ]
        if stats.snapshot.protocol.split_mode != "none"
        else []
    )
    children = []
    for index, option in enumerate(options):
        plan = build_task(
            source=task.site,
            city_key=cp.plan.identity.city_key,
            query=task.term,
            requirements=cp.plan.direction_requirements,
            order_path=(*cp.plan.order_path, index),
            filters={**cp.plan.identity.filters, option.param: option.value},
            split_path=(*cp.plan.split_path, option.dimension),
        )
        children.append(
            TaskRun(
                flow_run_id=flow.id,
                site=task.site,
                kind="list",
                term=task.term,
                filters_json=plan.identity.model_dump(mode="json")["filters"],
                filters_key=plan.identity.key,
                status="pending",
                checkpoint_json=ListCheckpoint(plan=plan, parent_task_id=task.id).model_dump(
                    mode="json"
                ),
            )
        )
    # A large homepage total permits splitting a parent, never skipping a leaf.
    run = session.get(SearchRun, p.search_run_id) if p.search_run_id else None
    reached_end = bool(
        run
        and run.status == "complete"
        and run.stop_reason == "platform_end"
        and run.batch_count == p.valid_prefix_pages
        and run.raw_item_count == p.valid_prefix_items
    )
    if (
        not children
        and platform_items(task.site, p.valid_prefix_pages, p.valid_prefix_items) < cap
        and not reached_end
    ):
        return False
    session.add_all(children)
    code = "platform_cap" if p.platform_total is not None else "cap_suspected"
    task.status = "expanded" if children else "truncated"
    task.stop_reason = code
    task.ended_at = task.updated_at = datetime.now(UTC)
    task.checkpoint_json = cp.model_copy(
        update={
            "coverage": "unproven" if children else "partial",
            "issues": (*cp.issues, Issue(task_id=task.id, code=code)),
        }
    ).model_dump(mode="json")
    session.flush()  # Children must exist before a parent is considered expanded.
    return True


def root_facts(tasks: list[TaskRun], flow: FlowRun) -> list[dict]:
    stats = RunStats.model_validate(flow.stats_json)
    lists = [task for task in tasks if task.kind == "list"]
    cps = {task.id: ListCheckpoint.model_validate(task.checkpoint_json) for task in lists}
    by_parent: dict[int, list[TaskRun]] = {}
    for task in lists:
        parent = cps[task.id].parent_task_id
        if parent is not None:
            by_parent.setdefault(parent, []).append(task)

    def summarize(task):
        cp = cps[task.id]
        children = by_parent.get(task.id, [])
        if task.status != "expanded":
            coverage = (
                "partial"
                if task.status in {"failed", "truncated", "superseded", "paused"}
                else cp.coverage
            )
            targets = [
                min(
                    r.requested_depth.items if r.requested_depth.kind == "items" else float("inf"),
                    ceil(r.take_ratio * cp.progress.platform_total)
                    if cp.progress.platform_total is not None
                    else float("inf"),
                )
                for r in cp.plan.direction_requirements
            ]
            satisfied = task.status == "completed" and (
                coverage == "complete"
                or (
                    task.stop_reason == "platform_end"
                    and cp.progress.stop_reason == "platform_end"
                    and boss_cap_window(task, cp, stats)
                )
                or (
                    cp.progress.filter_applied is True
                    and cp.progress.valid_prefix_pages > 0
                    and cp.progress.valid_prefix_items >= max(targets)
                )
            )
            return coverage, list(cp.issues), satisfied
        if not children:
            return "partial", list(cp.issues), False
        results = [summarize(child) for child in children]
        options = [o for o in stats.snapshot.protocol.split_options if o.refines]
        exhaustive = bool(options) and all(o.exhaustiveness == "verified" for o in options)
        coverage = (
            "partial"
            if any(r[0] == "partial" for r in results)
            else "complete"
            if exhaustive and all(r[0] == "complete" for r in results)
            else "unproven"
        )
        issues = [issue for r in results for issue in r[1]]
        if not exhaustive:
            issues.append(Issue(task_id=task.id, code="partition_unproven"))
        return coverage, issues, exhaustive and all(r[2] for r in results)

    return [
        {
            "task": task,
            "checkpoint": cps[task.id],
            "coverage": result[0],
            "issues": result[1],
            "satisfied": result[2],
        }
        for task in lists
        if cps[task.id].parent_task_id is None
        for result in [summarize(task)]
    ]


def eligible_traversal_evidence(flow: FlowRun, root: dict) -> bool:
    return bool(
        flow.status == "completed"
        and root["coverage"] == "complete"
        and root["checkpoint"].plan.identity.city_code
    )
