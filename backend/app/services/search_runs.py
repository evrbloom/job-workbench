from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.job import (
    CaptureAnomaly,
    FlowRun,
    Job,
    RawResponse,
    ResultBatch,
    SearchObservation,
    SearchRun,
    TaskRun,
)
from app.schemas import CaptureInput
from app.services.search_filters import normalized_filters
from app.sources.config import site_config
from app.sources.types import ParsedCapture, ParsedItemFailure, ParsedJob, SiteSource

if TYPE_CHECKING:
    from app.services.capture_ingest import ApplyResult


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _first(value: str | list[str] | None) -> str | None:
    if isinstance(value, str) and value:
        return value
    if isinstance(value, list):
        return next((item for item in value if item), None)
    return None


def _page_params(page_url: str | None) -> dict[str, str]:
    if not page_url:
        return {}
    return {
        key: values[0]
        for key, values in parse_qs(urlsplit(page_url).query, keep_blank_values=True).items()
        if values
    }


def _context(capture: CaptureInput) -> tuple[str | None, str | None, dict[str, Any]]:
    config = site_config(capture.source)
    page_params = _page_params(capture.page_url)
    raw_term = _first(capture.sanitized_params.get(config.query_param)) or page_params.get(
        config.query_param
    )
    term = raw_term.strip() or None if raw_term else None
    city_code = _first(capture.sanitized_params.get(config.city_param)) or page_params.get(
        config.city_param
    )
    context_params = {config.query_param, config.city_param}
    ignored_params = context_params | config.pagination_params | config.non_filter_params
    filters: dict[str, Any] = {}
    for key, value in capture.sanitized_params.items():
        if key in ignored_params:
            continue
        normalized = normalized_filters(capture.source, {key: value}).get(key)
        if normalized is not None:
            filters[key] = normalized
    for key, value in page_params.items():
        if key not in ignored_params and key not in filters:
            normalized = normalized_filters(capture.source, {key: value}).get(key)
            if normalized is not None:
                filters[key] = normalized
    return term, city_code, normalized_filters(capture.source, filters)


def _latest_page_run(session: Session, source: SiteSource, page_load_id: str) -> SearchRun | None:
    return session.scalar(
        select(SearchRun)
        .where(SearchRun.source == source, SearchRun.page_load_id == page_load_id)
        .order_by(SearchRun.id.desc())
        .limit(1)
    )


def _finish_previous_page(
    session: Session,
    *,
    source: SiteSource,
    page_load_id: str,
    observed_at: datetime,
) -> None:
    previous = session.scalar(
        select(SearchRun)
        .where(
            SearchRun.source == source,
            SearchRun.status == "running",
            SearchRun.page_load_id != page_load_id,
        )
        .order_by(SearchRun.started_at.desc(), SearchRun.id.desc())
        .limit(1)
    )
    if previous is not None and previous.task_run_id:
        previous_task = session.get(TaskRun, previous.task_run_id)
        if previous_task and (previous_task.checkpoint_json or {}).get("schemaVersion") == 2:
            return  # A different page, including a stale capture, cannot mutate V2 proof.
    if previous is not None:
        previous.status = "partial"
        previous.stop_reason = "navigation"
        previous.ended_at = observed_at


def _create_run(
    session: Session,
    capture: CaptureInput,
    observed_at: datetime,
    context: tuple[str | None, str | None, dict[str, Any]],
) -> SearchRun:
    term, city_code, filters = context
    task_run_id = _valid_task_run_id(session, capture)
    v2_task = session.get(TaskRun, task_run_id) if task_run_id else None
    v2_capture = bool(v2_task and (v2_task.checkpoint_json or {}).get("schemaVersion") == 2)
    if v2_capture:
        filters = dict(v2_task.checkpoint_json["plan"]["identity"]["filters"])
    run = SearchRun(
        # Legacy search_queries rows remain readable, but new runs are classified
        # through profile.toml instead of the retired seed hierarchy.
        query_id=None,
        task_run_id=task_run_id,
        execution_epoch=capture.execution_epoch if v2_capture else None,
        task_attempt=capture.task_attempt if v2_capture else None,
        page_load_id=capture.page_load_id,
        source=capture.source,
        term=term,
        city_code=city_code,
        filters_json=filters,
        run_type="adhoc",
        started_at=observed_at,
    )
    session.add(run)
    session.flush()
    return run


def _valid_task_run_id(session: Session, capture: CaptureInput) -> int | None:
    if capture.task_run_id is None:
        return None
    task = session.get(TaskRun, capture.task_run_id)
    if task is None or task.site != capture.source or task.kind != "list":
        return None
    flow = session.get(FlowRun, task.flow_run_id)
    if flow is not None and (flow.stats_json or {}).get("schemaVersion") == 2:
        from app.services.search_execution_facts import capture_task

        valid = capture_task(session, capture)
        return valid.id if valid else None
    return None  # Legacy executions are read-only after migration 022.


def _page_number(capture: CaptureInput) -> int | None:
    config = site_config(capture.source)
    value = _first(capture.sanitized_params.get(config.page_number_param))
    if value and value.isdigit() and int(value) >= config.page_index_base:
        return int(value)
    return None


def _zero_based_page_number(capture: CaptureInput) -> int | None:
    config = site_config(capture.source)
    page = _page_number(capture)
    return page - config.page_index_base if page is not None else None


def _page_size(capture: CaptureInput) -> int | None:
    value = _first(capture.sanitized_params.get("pageSize"))
    return int(value) if value and value.isdigit() and int(value) > 0 else None


def _is_first_page(capture: CaptureInput, parsed: ParsedCapture) -> bool:
    first_rank = _first_platform_rank(parsed, capture)
    return first_rank == 1 or _page_number(capture) == site_config(capture.source).page_index_base


def _first_platform_rank(parsed: ParsedCapture, capture: CaptureInput) -> int | None:
    first = parsed.items[0] if parsed.items else None
    if isinstance(first, ParsedJob) and first.platform_rank is not None:
        return first.platform_rank
    page_number = _page_number(capture)
    config = site_config(capture.source)
    batch_size = config.batch_size
    if config.derive_rank_from_page and page_number is not None and batch_size > 0:
        return (page_number - config.page_index_base) * batch_size + 1
    return None


def _platform_rank(parsed_item: ParsedJob, capture: CaptureInput, position: int) -> int | None:
    if parsed_item.platform_rank is not None:
        return parsed_item.platform_rank
    first_rank = _first_platform_rank(ParsedCapture(items=[parsed_item]), capture)
    return first_rank + position - 1 if first_rank is not None else None


def _run_job_ids(session: Session, run: SearchRun) -> set[int]:
    return set(
        session.scalars(select(SearchObservation.job_id).where(SearchObservation.run_id == run.id))
    )


def _context_matches(
    run: SearchRun,
    context: tuple[str | None, str | None, dict[str, Any]],
) -> bool:
    term, city_code, filters = context
    return run.term == term and run.city_code == city_code and run.filters_json == filters


def _select_run(
    session: Session,
    *,
    capture: CaptureInput,
    parsed: ParsedCapture,
    observed_at: datetime,
) -> SearchRun:
    context = _context(capture)
    task_run_id = _valid_task_run_id(session, capture)
    current = _latest_page_run(session, capture.source, capture.page_load_id)
    if task_run_id:
        task = session.get(TaskRun, task_run_id)
        if (task.checkpoint_json or {}).get("schemaVersion") == 2:
            context = (context[0], context[1], task.checkpoint_json["plan"]["identity"]["filters"])
    if current is None:
        _finish_previous_page(
            session,
            source=capture.source,
            page_load_id=capture.page_load_id,
            observed_at=observed_at,
        )
        return _create_run(session, capture, observed_at, context)

    if current.task_run_id and current.task_run_id != task_run_id:
        previous_task = session.get(TaskRun, current.task_run_id)
        if previous_task and (previous_task.checkpoint_json or {}).get("schemaVersion") == 2:
            return _create_run(session, capture, observed_at, context)

    boundary = (
        current.status != "running"
        or not _context_matches(current, context)
        or current.task_run_id != task_run_id
        or (_is_first_page(capture, parsed) and current.batch_count > 0)
    )
    if not boundary:
        return current

    if current.status == "running":
        restarted_same_context = (
            _context_matches(current, context)
            and current.batch_count == 1
            and _is_first_page(capture, parsed)
        )
        current.status = "superseded" if restarted_same_context else "partial"
        current.stop_reason = (
            "restarted_same_context" if restarted_same_context else "context_changed"
        )
        current.ended_at = observed_at
    return _create_run(session, capture, observed_at, context)


def _record_rank_mismatch(
    session: Session,
    *,
    run: SearchRun,
    page_url: str | None,
    mismatch_count: int,
    first_mismatch: dict[str, int],
    observed_at: datetime,
) -> None:
    session.add(
        CaptureAnomaly(
            source=run.source,
            kind="platform_rank_mismatch",
            run_id=run.id,
            url=page_url,
            detail=json.dumps(
                {"count": mismatch_count, "first": first_mismatch},
                separators=(",", ":"),
            ),
            occurred_at=observed_at,
        )
    )


def _two_batches_without_new_jobs(session: Session, run: SearchRun) -> bool:
    batches = list(
        session.scalars(
            select(ResultBatch)
            .where(ResultBatch.run_id == run.id)
            .order_by(ResultBatch.seq.desc())
            .limit(2)
        )
    )
    if len(batches) < 2:
        return False
    return all(
        not session.scalar(
            select(func.count(SearchObservation.id)).where(
                SearchObservation.batch_id == batch.id,
                SearchObservation.dup_in_run.is_(False),
            )
        )
        for batch in batches
    )


def _has_rank_gaps(session: Session, run: SearchRun) -> bool:
    ranks = session.execute(
        select(
            func.count(func.distinct(SearchObservation.rank_abs)),
            func.max(SearchObservation.rank_abs),
        ).where(SearchObservation.run_id == run.id)
    ).one()
    distinct_ranks, max_rank = ranks
    return bool(max_rank) and distinct_ranks < max_rank


def process_search_capture(
    session: Session,
    *,
    raw: RawResponse,
    capture: CaptureInput,
    parsed: ParsedCapture,
    applied: ApplyResult,
) -> SearchRun:
    observed_at = _as_utc(capture.received_at)
    run = _select_run(
        session,
        capture=capture,
        parsed=parsed,
        observed_at=observed_at,
    )
    batch_seq = run.batch_count + 1
    batch = ResultBatch(
        run_id=run.id,
        seq=batch_seq,
        raw_response_id=raw.id,
        item_count=len(parsed.items),
        has_more=bool(parsed.has_more),
        res_count=parsed.res_count,
        received_at=observed_at,
    )
    session.add(batch)
    session.flush()

    seen_job_ids = _run_job_ids(session, run)
    new_job_ids: set[int] = set()
    rank_start = run.raw_item_count
    mismatch_count = 0
    first_mismatch: dict[str, int] | None = None
    batch_max_rank = 0
    zero_based_page = _zero_based_page_number(capture)
    page_size = site_config(capture.source).native_page_size or _page_size(capture)
    for position, (parsed_item, job_id, created) in enumerate(
        zip(parsed.items, applied.job_ids, applied.created_flags, strict=True), start=1
    ):
        if isinstance(parsed_item, ParsedItemFailure) or job_id is None:
            continue
        if not isinstance(parsed_item, ParsedJob):
            continue
        platform_rank = _platform_rank(parsed_item, capture, position)
        rank_abs = (
            platform_rank
            if (site_config(capture.source).absolute_platform_rank and platform_rank is not None)
            else rank_start + position
        )
        batch_max_rank = max(batch_max_rank, rank_abs)
        duplicate = job_id in seen_job_ids
        session.add(
            SearchObservation(
                run_id=run.id,
                batch_id=batch.id,
                job_id=job_id,
                rank_abs=rank_abs,
                platform_rank=platform_rank,
                batch_seq=batch_seq,
                pos_in_batch=position,
                dup_in_run=duplicate,
                is_promoted=parsed_item.is_promoted,
                flags_json=(
                    {
                        site_config(capture.source).page_number_param: zero_based_page,
                        "page_slot": position,
                    }
                    if site_config(capture.source).page_index_base == 0
                    and zero_based_page is not None
                    else {}
                ),
                seen_at=observed_at,
            )
        )
        if platform_rank is not None and platform_rank != rank_abs:
            mismatch_count += 1
            if first_mismatch is None:
                first_mismatch = {
                    "position": position,
                    "rankAbs": rank_abs,
                    "platformRank": platform_rank,
                }
        if not duplicate:
            seen_job_ids.add(job_id)
            job = session.get(Job, job_id)
            if job is not None:
                job.seen_run_count += 1
        if created:
            new_job_ids.add(job_id)

    if first_mismatch is not None:
        _record_rank_mismatch(
            session,
            run=run,
            page_url=capture.page_url,
            mismatch_count=mismatch_count,
            first_mismatch=first_mismatch,
            observed_at=observed_at,
        )

    run.batch_count = batch_seq
    run.raw_item_count += len(parsed.items)
    run.unique_job_count = len(seen_job_ids)
    run.new_job_count += len(new_job_ids)
    run.max_rank = max(run.max_rank, batch_max_rank or run.raw_item_count)
    run.res_count = parsed.res_count
    run.total_count = parsed.total_count
    run.platform_lid = parsed.platform_lid
    session.flush()

    task = session.get(TaskRun, run.task_run_id) if run.task_run_id else None
    v2_capture = bool(task and (task.checkpoint_json or {}).get("schemaVersion") == 2)
    if capture.blocked:
        run.status = "blocked"
        run.stop_reason = "login_expired"
        run.ended_at = observed_at
    elif (
        (
            not parsed.items
            and not parsed.failures
            and (parsed.total_count == 0 or parsed.res_count == 0)
        )
        or parsed.has_more is False
        or bool(
            site_config(capture.source).completion_mode == "rank_total"
            and parsed.total_count
            and batch_max_rank >= parsed.total_count
        )
        or bool(
            site_config(capture.source).completion_mode == "page_total"
            and parsed.total_count
            and zero_based_page is not None
            and page_size is not None
            and (zero_based_page + 1) * page_size >= parsed.total_count
        )
    ):
        run.status = "complete"
        run.stop_reason = "platform_end"
        run.ended_at = observed_at
        if _has_rank_gaps(session, run):
            # Pages or items are missing: do not report the search as complete.
            run.status = "partial"
            run.stop_reason = "rank_gaps"
        search_cap = site_config(capture.source).search_cap
        from app.sources.config import platform_items

        positions = platform_items(capture.source, (zero_based_page or 0) + 1, run.raw_item_count)
        run.truncated = (
            search_cap > 0
            and positions >= search_cap
            and bool(run.res_count and run.res_count > positions)
        )
    elif _two_batches_without_new_jobs(session, run):
        run.status = "complete"
        run.stop_reason = "no_new"
        run.ended_at = observed_at
    if v2_capture:
        from app.services.search_execution_facts import observe

        observe(session, task, run, capture, parsed)
    return run


def block_run_for_capture(session: Session, capture: CaptureInput) -> None:
    config = site_config(capture.source)
    if capture.code not in config.blocking_codes and capture.kind != "non_json":
        return
    run = _latest_page_run(session, capture.source, capture.page_load_id)
    if run is None and capture.endpoint_key == "search":
        run = _create_run(
            session,
            capture,
            _as_utc(capture.received_at),
            _context(capture),
        )
    if run is not None and run.status == "running":
        run.status = "blocked"
        run.stop_reason = (
            "login_expired"
            if capture.code in config.login_expired_codes
            else "rate_limited"
            if capture.code in config.rate_limit_codes
            else "non_json"
        )
        run.ended_at = _as_utc(capture.received_at)
