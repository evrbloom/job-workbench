"""Real Flow API and assembly cases; explicitly loaded only after activation."""

from __future__ import annotations

import hashlib
import importlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from app.offline_safety import require_database_path

require_database_path()

O1 = "00000000-0000-4000-8000-000000000401"
O2 = "00000000-0000-4000-8000-000000000402"
REQUEST_ID = "00000000-0000-4000-8000-000000000301"
PAGE = "synthetic-s3-page-0001"
SELECTION = {
    "source": "boss",
    "cities": ["hangzhou"],
    "directions": ["software"],
    "preset": "daily",
}


def freeze(value):
    return json.loads(json.dumps(value, ensure_ascii=False))


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def snapshot(factory):
    from app.models import job as models
    from sqlalchemy import select

    names = (
        "FlowRun",
        "TaskRun",
        "SiteExecutionClaim",
        "AutomationSetting",
        "RiskEvent",
        "RiskPermit",
        "InteractionEvent",
        "RawResponse",
        "SearchRun",
        "ResultBatch",
        "SearchObservation",
        "Job",
        "JobSnapshot",
        "CaptureAnomaly",
    )
    rows = {}
    with factory() as session:
        for name in names:
            model = getattr(models, name)
            items = []
            for obj in session.scalars(
                select(model).order_by(*model.__table__.primary_key.columns)
            ):
                item = {}
                for col in model.__table__.columns:
                    value = getattr(obj, col.key)
                    if hasattr(value, "isoformat"):
                        value = value.isoformat()
                    elif isinstance(value, bytes):
                        value = {"bytes_sha256": hashlib.sha256(value).hexdigest()}
                    item[col.key] = value
                items.append(item)
            rows[name] = items
    return freeze(rows)


def api(client, ctx, method, path, body=None, expected=200):
    response = client.request(method, path, **({"json": body} if body is not None else {}))
    row = {
        "method": method,
        "path": path,
        "request": freeze(body),
        "status": response.status_code,
        "response": response.json(),
    }
    ctx["requests"].append(row)
    assert response.status_code == expected, row
    return response.json()


def task_of(status, kind="list"):
    return next(t for t in status["tasks"] if t["kind"] == kind)


def start(client, factory, ctx, default=False):
    current = api(client, ctx, "GET", "/api/flows/current?source=boss")
    assert current["flow"] is None and current["automationEnabled"] is not default
    assert current["selectionOptions"]["defaultCities"] == ["hangzhou"]
    assert current["confirmationRequired"] is False
    assert current["listingLockedUntil"] is None and current["detailLockedUntil"] is None
    assert current["listingBudget"]["used"] == 0 and current["listingBudget"]["exhausted"] is False
    preview = api(client, ctx, "POST", "/api/flows/preview", SELECTION)
    if not default:
        assert preview["rootTaskCount"] == preview["requirementsCount"] == 1
        assert preview["roots"][0]["identity"]["query"] == "软件工程师"
        assert preview["roots"][0]["url"].startswith("https://flow.example.invalid/search?")
    body = {
        **SELECTION,
        "requestId": REQUEST_ID,
        "planDigest": preview["planDigest"],
        "expectedCurrentRunId": None,
        "executorOwnerId": O1,
    }
    claim = api(client, ctx, "POST", "/api/flows/start-intents", body)
    assert claim["status"] == "flow_pending"
    if default:
        return preview, body, None
    ctx["start_before"] = snapshot(factory)
    try:
        status = api(client, ctx, "POST", "/api/flows/start", body)
    finally:
        ctx["start_after"] = snapshot(factory)
        ctx["start_facts_unchanged"] = ctx["start_before"] == ctx["start_after"]
    assert status["flow"]["status"] == "running" and status["flow"]["executorOwnerId"] == O1
    assert task_of(status)["status"] == "running" and task_of(status, "jd")["status"] == "pending"
    assert len(status["tasks"]) == 2
    facts = snapshot(factory)
    assert len(facts["FlowRun"]) == 1 and len(facts["SiteExecutionClaim"]) == 1
    assert facts["SiteExecutionClaim"][0]["status"] == "confirmed"
    assert facts["SiteExecutionClaim"][0]["confirmed_flow_run_id"] == status["flow"]["id"]
    assert not facts["RawResponse"] and not facts["SearchRun"]
    return preview, body, status


def event_body(status, event="progress"):
    task = task_of(status)
    return {
        "executorOwnerId": status["flow"]["executorOwnerId"],
        "executionEpoch": status["flow"]["executionEpoch"],
        "attempt": task["checkpoint"]["progress"]["attempt"],
        "pageLoadId": PAGE,
        "eventSeq": 0,
        "event": event,
    }


def reject_unchanged(client, factory, ctx, path, body, message):
    from sqlalchemy import event

    before = snapshot(factory)
    events = []
    with factory() as session:
        engine = session.get_bind()

    def rollback(conn):
        events.append("ROLLBACK")

    event.listen(engine, "rollback", rollback)
    try:
        response = api(client, ctx, "POST", path, body, expected=409)
    finally:
        event.remove(engine, "rollback", rollback)
    after = snapshot(factory)
    ctx.update(
        before=before,
        after=after,
        before_sha256=digest(before),
        after_sha256=digest(after),
        transaction_events=events,
    )
    assert response == {"detail": message}, response
    assert events and before == after


def admission(client, ctx, status):
    flow = status["flow"]
    body = {
        "executionEpoch": flow["executionEpoch"],
        "executorOwnerId": flow["executorOwnerId"],
        "taskRunId": flow["currentTaskId"],
        "attempt": task_of(status)["checkpoint"]["progress"]["attempt"],
        "actionKind": "navigate",
        "pageLoadId": None,
    }
    response = api(client, ctx, "POST", f"/api/flows/{flow['id']}/listing-admission", body)
    assert response["allowed"] is True and response["reason"] is None
    assert response["listingBudget"]["exhausted"] is False


def run_flow(case, client, factory, ctx):
    preview, body, status = start(client, factory, ctx, default=case == "F08")
    if case == "F08":
        from app.config_bundle import config_bundle

        assert all(
            not site["automation_enabled"] for site in config_bundle().resolved_sites.values()
        )
        reject_unchanged(client, factory, ctx, "/api/flows/start", body, "automation disabled")
        return ctx
    flow_id = status["flow"]["id"]
    if case == "F01":
        before = snapshot(factory)
        repeated = api(client, ctx, "POST", "/api/flows/start", body)
        api(client, ctx, "POST", "/api/flows/start-intents", body)
        after = snapshot(factory)
        ctx.update(before=before, after=after)
        assert before == after and repeated["flow"]["id"] == flow_id
    elif case == "F02":
        reject_unchanged(
            client,
            factory,
            ctx,
            "/api/flows/start",
            dict(body, executorOwnerId=O2),
            "idempotency_mismatch",
        )
    elif case in {"F03", "F04", "F05"}:
        old = event_body(status)
        paused = api(
            client,
            ctx,
            "POST",
            f"/api/flows/{flow_id}/pause",
            {"expectedEpoch": old["executionEpoch"], "reason": "user_pause"},
        )
        status = api(
            client,
            ctx,
            "POST",
            f"/api/flows/{flow_id}/resume",
            {"expectedEpoch": paused["flow"]["executionEpoch"], "executorOwnerId": O2},
        )
        current = event_body(status)
        assert current["executorOwnerId"] == O2
        assert (
            current["executionEpoch"] > old["executionEpoch"]
            and current["attempt"] > old["attempt"]
        )
        field = {"F03": "executorOwnerId", "F04": "executionEpoch", "F05": "attempt"}[case]
        stale = dict(current, **{field: old[field]})
        assert sum(stale[k] != current[k] for k in current) == 1 and stale["attempt"] >= 1
        path = f"/api/flows/{flow_id}/tasks/{status['flow']['currentTaskId']}"
        reject_unchanged(
            client,
            factory,
            ctx,
            path,
            stale,
            "stale task attempt" if case == "F05" else "stale execution binding",
        )
        ctx.update(old_tuple=old, current_tuple=current, stale_field=field)
    elif case == "F06":
        admission(client, ctx, status)
        path = f"/api/flows/{flow_id}/tasks/{status['flow']['currentTaskId']}"
        reject_unchanged(
            client,
            factory,
            ctx,
            path,
            event_body(status, "natural_end"),
            "natural endpoint has not been proved",
        )
        task = next(t for t in ctx["after"]["TaskRun"] if t["kind"] == "list")
        p = task["checkpoint_json"]["progress"]
        assert task["status"] == "running" and p["validPrefixPages"] == p["validPrefixItems"] == 0
        assert p["searchRunId"] is None and p["lastEventSeq"] == -1
        assert not ctx["after"]["FlowRun"][0]["stats_json"]["settlements"]
    elif case == "F07":
        admission(client, ctx, status)
        capture_advance(client, factory, ctx, preview, status)
    else:
        raise ValueError("Unknown Flow case")
    result = snapshot(factory)
    if case != "F07":
        assert not result["RawResponse"] and not result["SearchRun"]
        assert all(t["status"] != "waiting" for t in result["TaskRun"] if t["kind"] == "jd")
    return ctx


def capture_advance(client, factory, ctx, preview, status):
    from app.models.job import RawResponse
    from app.services.capture_ingest import decode_raw_body
    from sqlalchemy import event, select

    task = task_of(status)
    flow = status["flow"]
    now = datetime.now(UTC)
    from zoneinfo import ZoneInfo

    assert now.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat() == flow["localDate"]
    sent = {
        "source": "boss",
        "endpointKey": "search",
        "method": "POST",
        "path": "/wapi/zpgeek/search/joblist.json",
        "sanitizedParams": {
            "query": "软件工程师",
            "city": "101210100",
            "page": "1",
            "pageSize": "15",
        },
        "httpStatus": 200,
        "code": 0,
        "body": {
            "code": 0,
            "zpData": {
                "jobList": [
                    {
                        "encryptJobId": "synthetic-s3-001",
                        "jobName": "软件工程师",
                        "brandName": "纸桥合成实验室",
                        "cityName": "杭州",
                        "salaryDesc": "12-18K",
                    }
                ],
                "hasMore": False,
                "totalCount": 1,
                "resCount": 1,
            },
        },
        "receivedAt": now.isoformat(),
        "pageUrl": preview["roots"][0]["url"],
        "pageLoadId": PAGE,
        "seq": 1,
        "origin": "user",
        "flowRunId": flow["id"],
        "taskRunId": task["id"],
        "executionEpoch": flow["executionEpoch"],
        "taskAttempt": task["checkpoint"]["progress"]["attempt"],
        "executorOwnerId": flow["executorOwnerId"],
    }
    before = snapshot(factory)
    response = api(client, ctx, "POST", "/api/captures", {"captures": [sent]})
    after = snapshot(factory)
    ctx.update(before=before, after=after, capture=sent)
    assert {k: response[k] for k in ("stored", "parsed", "partial", "failed", "duplicates")} == {
        "stored": 1,
        "parsed": 1,
        "partial": 0,
        "failed": 0,
        "duplicates": 0,
    }
    assert response["items"][0]["status"] == "parsed" and response["items"][0]["jobCount"] == 1
    assert response["items"][0]["jobsCreated"] == 1
    for name in (
        "Job",
        "JobSnapshot",
        "RawResponse",
        "SearchRun",
        "ResultBatch",
        "SearchObservation",
    ):
        assert len(after[name]) == 1, (name, after[name])
    assert after["Job"][0]["capture_count"] == 1
    raw = after["RawResponse"][0]
    assert raw["parse_status"] == "parsed" and raw["parser_version"] == "boss-v1"
    run = after["SearchRun"][0]
    assert (
        run["task_run_id"],
        run["execution_epoch"],
        run["task_attempt"],
        run["page_load_id"],
    ) == (task["id"], sent["executionEpoch"], sent["taskAttempt"], PAGE)
    assert run["batch_count"] == run["raw_item_count"] == run["unique_job_count"] == 1
    assert run["status"] == "complete" and run["stop_reason"] == "platform_end"
    assert after["SearchObservation"][0]["rank_abs"] == 1
    with factory() as session:
        assert decode_raw_body(session.scalar(select(RawResponse))) == sent["body"]
    writes = []
    with factory() as session:
        engine = session.get_bind()

    def on_sql(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().split(None, 1)[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            writes.append(statement)

    event.listen(engine, "before_cursor_execute", on_sql)
    try:
        latest = api(client, ctx, "GET", f"/api/flows/{flow['id']}")
        current = api(client, ctx, "GET", "/api/flows/current?source=boss")
    finally:
        event.remove(engine, "before_cursor_execute", on_sql)
    assert not writes and snapshot(factory) == after
    assert latest["flow"] == current["flow"]
    listing, jd = task_of(latest), task_of(latest, "jd")
    assert listing["status"] == "completed" and listing["stopReason"] == "natural_end"
    assert listing["checkpoint"]["coverage"] == "complete"
    p = listing["checkpoint"]["progress"]
    assert p["searchRunId"] == run["id"] and p["pageLoadId"] == PAGE
    assert p["validPrefixPages"] == p["validPrefixItems"] == p["platformTotal"] == 1
    assert p["filterApplied"] is True
    assert latest["flow"]["status"] == jd["status"] == "waiting"
    assert latest["flow"]["currentTaskId"] == jd["id"]
    assert latest["flow"]["executionEpoch"] == flow["executionEpoch"]
    assert latest["flow"]["executorOwnerId"] == flow["executorOwnerId"]
    assert latest["flow"]["stats"]["settlements"]
    from app.services.search_jd import candidate_scope, observed_scope

    with factory() as session:
        matched, recent, entries = observed_scope(session, "boss")
        ids_match, ids_recent, _ = observed_scope(
            session, "boss", candidate_jobs=candidate_scope(session, "boss"), ids_only=True
        )
    job_id = after["Job"][0]["id"]
    assert dict(matched) == {job_id: {"软件工程师"}} and recent == {job_id}
    assert set(ids_match) == ids_recent == {job_id}
    assert len(entries) == 1 and entries[0].priority == "p0"
    assert snapshot(factory) == after
    ctx.update(
        final_status=latest,
        get_sql_writes=writes,
        raw_body_matches=True,
        observed_scope={
            "matched": {str(k): sorted(v) for k, v in matched.items()},
            "recent": sorted(recent),
            "ids_only": sorted(ids_match),
            "entries": [vars(v) for v in entries],
            "read_only": True,
        },
    )


def consumer_receipt(bundle, overlay=True):
    from app.config_bundle import config_bundle
    from app.services.job_rules import _path, load_rules
    from app.services.match_score import _config_path, load_match_rules
    from app.services.scope import scope_service
    from app.services.search_models import Selection
    from app.services.search_plan import load_search_plan
    from app.services.search_planner import compile_selection
    from app.sources.config import site_configs

    assert config_bundle() is bundle and len(bundle.raw) == 8
    sites = site_configs()
    for source, config in sites.items():
        assert config.enabled == bundle.resolved_sites[source]["enabled"]
        assert config.automation_enabled == bundle.resolved_sites[source]["automation_enabled"]
    assert scope_service.scope("boss") is bundle.scopes["boss"]
    assert load_rules() == bundle.company_rules
    assert _path() == bundle.config_dir / "rules.toml"
    assert _config_path() == bundle.config_dir / "match_rules.toml"
    before = digest(bundle.raw)
    matching = load_match_rules()
    assert digest(bundle.raw) == before
    assert matching["location"]["allowed_cities"] == [
        city.label for city in bundle.shared_match_scope().cities.values()
    ]
    assert matching["hard_exclude"]["company_flags"] == sorted(
        bundle.shared_match_scope().excluded_employment_flags
    )
    plan = compile_selection(Selection(**SELECTION))
    assert plan == compile_selection(Selection(**SELECTION), bundle=bundle)
    entries = load_search_plan()
    if overlay:
        assert {s for s, config in sites.items() if config.enabled} == {"boss"}
        assert len(plan.roots) == 1 and plan.roots[0].identity.query == "软件工程师"
        assert {entry.source for entry in entries} == {"boss"}
    from app.sources.liepin.urls import DETAIL_ID_OFFSET

    assert DETAIL_ID_OFFSET == bundle.resolved_sites["liepin"]["detail_id_offset"]
    return {
        "bundle_dir": str(bundle.config_dir),
        "getter_same_object": True,
        "raw_count": len(bundle.raw),
        "bundle_raw_unchanged_by_rule_loaders": True,
        "company_rules_path": str(_path()),
        "match_rules_path": str(_config_path()),
        "site_configs": {
            s: {"enabled": c.enabled, "automation_enabled": c.automation_enabled}
            for s, c in sites.items()
        },
        "scope_same_object": True,
        "planner_default_equals_explicit_bundle": True,
        "plan_digest": plan.plan_digest,
        "daily_roots": [r.model_dump(mode="json") for r in plan.roots],
        "legacy_projection": [
            {"source": e.source, "term": e.term, "priority": e.priority, "automated": e.automated}
            for e in entries
        ],
        "liepin_import_constant": DETAIL_ID_OFFSET,
    }


def assembly(case, cfg, root, writer):
    path = root / "flow-config"
    already = False
    expected = (RuntimeError,)
    if case == "A02":
        invoke = lambda: cfg.bind_offline_flow_bundle(root / "arbitrary-config")
        expected = (TypeError,)
    elif case in {"A03", "A04"}:
        path.rename(root / "different-config")
        if case == "A04":
            path.symlink_to(root / "different-config", target_is_directory=True)
        invoke = cfg.bind_offline_flow_bundle
        expected = (PermissionError,)
    elif case == "A05":
        member = path / "profile.toml"
        member.rename(root / "other-profile.toml")
        member.symlink_to(root / "other-profile.toml")
        invoke = cfg.bind_offline_flow_bundle
        expected = (PermissionError,)
    elif case == "A06":
        (path / "extra.toml").write_text("unexpected=true\n")
        invoke = cfg.bind_offline_flow_bundle
        expected = (ValueError,)
    elif case == "A07":
        importlib.import_module("app.services.unit_values")
        invoke = cfg.bind_offline_flow_bundle
    elif case in {"A08", "A11"}:
        original = cfg.config_bundle()
        if case == "A11":
            cfg.clear_config_bundle_cache()
        invoke = cfg.bind_offline_flow_bundle
        assert all(not s["automation_enabled"] for s in original.resolved_sites.values())
    elif case in {"A09", "A10"}:
        original = cfg.bind_offline_flow_bundle()
        already = True
        assert cfg.config_bundle() is original
        if case == "A10":
            cfg.clear_config_bundle_cache()
        invoke = cfg.bind_offline_flow_bundle
    elif case in {"A12", "A13", "A14", "A15", "A16", "A17", "A18", "A19", "A20"}:
        mutations = {
            "A12": ("profile.toml", "version = 2", "version = 2\nunexpected = true"),
            "A13": (
                "policy_templates.toml",
                "action_min_interval_seconds = 60",
                "action_min_interval_seconds = 1",
            ),
            "A14": ("guardrails.toml", "baseline = 20", "baseline = 19"),
            "A15": ("README.md", "#directions", "#missing_reference"),
            "A16": ("sites.toml", 'scope = "demo"', 'scope = "missing"'),
            "A18": ("unit_values.toml", "core_depth = 10", "core_depth = 9"),
            "A19": (
                "rules.toml",
                'rule_version = "demo-s1-v1"',
                'rule_version = "synthetic-changed"',
            ),
            "A20": ("rules.toml", 'rule_version = "demo-s1-v1"', "rule_version = [unclosed"),
        }
        if case == "A17":
            with (path / "unit_values.toml").open("a") as handle:
                handle.write("\n[sources.liepin.defaults]\ncore_depth = 10\ntake_ratio = 1.0\n")
        else:
            name, old, new = mutations[case]
            file = path / name
            text = file.read_text()
            assert old in text
            file.write_text(text.replace(old, new, 1))
        if case in {"A18", "A19"}:
            # Prove full original semantic validation succeeds; whitelist still rejects publication.
            cfg.load_config_bundle(
                path, decisions_path=Path(__file__).resolve().parents[1] / "docs/decisions.md"
            )
        invoke = cfg.bind_offline_flow_bundle
        expected = (ValueError,)
    elif case == "A21":
        original = cfg.bind_offline_flow_bundle()
        return isolation_cases(root, cfg, original)
    else:
        raise ValueError("Unknown assembly case")
    before = cfg._offline_flow_bundle
    try:
        invoke()
    except expected as error:
        feedback = {"type": type(error).__name__, "message": str(error)}
    else:
        raise AssertionError("Invalid assembly unexpectedly accepted")
    fragments = {
        "A12": "unknown configuration key",
        "A13": "safety minimum",
        "A14": "baseline is immutable",
        "A15": "path does not exist",
        "A16": "missing policy template",
        "A17": "unit_values.sources",
        "A18": "five-change whitelist",
        "A19": "five-change whitelist",
    }
    if case in fragments:
        assert fragments[case] in feedback["message"], feedback
    if case == "A20":
        assert feedback["type"] == "TOMLDecodeError", feedback
    assert cfg._offline_flow_bundle is before
    assert (before is not None) is already
    assert "app.main" not in sys.modules and not (root / "synthetic.sqlite3").exists()
    if already:
        assert cfg.config_bundle() is original
    return {
        "rejection": feedback,
        "published_before": before is not None,
        "published_after": cfg._offline_flow_bundle is not None,
        "binding_unchanged": True,
        "app_imported": False,
        "database_created": False,
    }


def isolation_cases(root, cfg, selected):
    import socket
    import sqlite3
    import subprocess

    project = Path(__file__).resolve().parents[1]

    def connect():
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.connect(("127.0.0.1", 1))

    operations = {
        "network": connect,
        "dns": lambda: socket.getaddrinfo("flow.example.invalid", 443),
        "file_read": lambda: (project / "README.md").read_bytes(),
        "file_write": lambda: (project / (root.name + "-forbidden.txt")).write_text("synthetic"),
        "database": lambda: sqlite3.connect(str(root / "other.sqlite3")),
        "subprocess": lambda: subprocess.run(
            [sys.executable, "-c", "raise SystemExit(9)"], check=False
        ),
    }
    results = {}
    for name, operation in operations.items():
        try:
            operation()
        except PermissionError as error:
            results[name] = str(error)
        else:
            raise AssertionError(f"Original boundary accepted {name}")
    for name in ("bind", "udp"):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            try:
                if name == "bind":
                    sock.bind(("127.0.0.1", 0))
                else:
                    sock.sendto(b"synthetic", ("127.0.0.1", 1))
            except PermissionError as error:
                results[name] = str(error)
            else:
                raise AssertionError(f"Original boundary accepted {name}")
    assert cfg._offline_flow_bundle is selected and "app.main" not in sys.modules
    assert not (root / "synthetic.sqlite3").exists() and not (root / "other.sqlite3").exists()
    return {
        "denied_operations": results,
        "binding_unchanged": True,
        "app_imported": False,
        "database_created": False,
    }


def scope_queries(factory, ctx, label, expected):
    """All candidates intentionally include legacy jobs; both SQL paths must exclude them."""
    from app.models.job import Job
    from app.services.search_jd import observed_scope
    from sqlalchemy import event, select

    before = snapshot(factory)
    with factory() as session:
        engine = session.get_bind()
    writes = []

    def on_sql(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().split(None, 1)[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            writes.append(statement)

    event.listen(engine, "before_cursor_execute", on_sql)
    try:
        with factory() as session:
            normal, recent, entries = observed_scope(session, "boss")
            candidates = select(Job.id).where(Job.source == "boss")
            only_ids, ids_recent, ids_entries = observed_scope(
                session, "boss", candidate_jobs=candidates, ids_only=True
            )
            backlog_ids, _, _ = observed_scope(
                session, "boss", candidate_jobs=candidates, ids_only=True, need_recent=False
            )
    finally:
        event.remove(engine, "before_cursor_execute", on_sql)
    after = snapshot(factory)
    result = {
        "label": label,
        "normal": {str(k): sorted(v) for k, v in normal.items()},
        "recent": sorted(recent),
        "ids_only": sorted(only_ids),
        "ids_recent": sorted(ids_recent),
        "backlog_ids": sorted(backlog_ids),
        "entries": [vars(entry) for entry in entries],
        "before": before,
        "after": after,
        "sql_writes": writes,
        "all_candidates": [j["id"] for j in before["Job"]],
    }
    ctx.setdefault("scope_checks", []).append(result)
    assert not writes and before == after
    assert dict(normal) == expected and recent == set(expected)
    assert set(only_ids) == ids_recent == set(backlog_ids) == set(expected)
    assert not ids_entries
    assert {entry.term for entry in entries} == {
        term for terms in expected.values() for term in terms
    }
    return result


def manual_scope_capture(client, factory, ctx, key, city="101110100", label="西安"):
    from app.models.job import SearchRun
    from sqlalchemy import select

    page = "synthetic-r2-scope-" + key
    sent = {
        "source": "boss",
        "endpointKey": "search",
        "method": "POST",
        "path": "/wapi/zpgeek/search/joblist.json",
        "sanitizedParams": {"query": "软件工程师", "city": city, "page": "1", "pageSize": "15"},
        "httpStatus": 200,
        "code": 0,
        "body": {
            "code": 0,
            "zpData": {
                "jobList": [
                    {
                        "encryptJobId": "synthetic-r2-" + key,
                        "jobName": "软件工程师",
                        "brandName": "纸桥混合回归合成公司",
                        "cityName": label,
                        "salaryDesc": "12-18K",
                    }
                ],
                "hasMore": False,
                "totalCount": 1,
                "resCount": 1,
            },
        },
        "receivedAt": datetime.now(UTC).isoformat(),
        "pageUrl": "https://flow.example.invalid/history",
        "pageLoadId": page,
        "seq": 1,
        "origin": "user",
    }
    result = api(client, ctx, "POST", "/api/captures", {"captures": [sent]})
    assert result["parsed"] == result["stored"] == result["jobsCreated"] == 1
    assert result["failed"] == result["partial"] == 0
    with factory() as session:
        run = session.scalar(select(SearchRun).where(SearchRun.page_load_id == page))
        assert run is not None and run.task_run_id is None
        run_id = run.id
    data = snapshot(factory)
    job_id = next(o["job_id"] for o in data["SearchObservation"] if o["run_id"] == run_id)
    return run_id, job_id


def attach_scope_history(factory, run_id, *, frozen=None, legacy_name="today_collection"):
    """Associate real capture evidence with explicit, non-executable historical fixtures."""
    from app.models.job import FlowRun, SearchRun, TaskRun
    from app.services.search_execution_models import ListCheckpoint, RunStats

    now = datetime.now(UTC)
    with factory() as session:
        run = session.get(SearchRun, run_id)
        if frozen is None:
            stats = {}
            checkpoint = {"track": "main", "priority": "p0"}
            name = legacy_name
        else:
            stats = RunStats.model_validate(frozen["stats"]).model_dump(mode="json")
            checkpoint = ListCheckpoint.model_validate(frozen["checkpoint"]).model_dump(mode="json")
            checkpoint["progress"]["searchRunId"] = run.id
            checkpoint["progress"]["pageLoadId"] = run.page_load_id
            name = "search_collection"
        flow = FlowRun(
            flow=name,
            site="boss",
            trigger="manual",
            mode="daily",
            local_date=now.date().isoformat(),
            status="superseded",
            stats_json=stats,
            execution_epoch=2 if frozen else 0,
            ended_at=now,
        )
        session.add(flow)
        session.flush()
        task = TaskRun(
            flow_run_id=flow.id,
            site="boss",
            kind="list",
            term=run.term,
            filters_json={},
            filters_key=(
                ListCheckpoint.model_validate(checkpoint).plan.identity.key
                if frozen
                else "synthetic-r2-history-" + str(run.id)
            ),
            status="completed" if frozen else "superseded",
            checkpoint_json=checkpoint,
            pages=1,
            jobs=1,
            new_jobs=1,
        )
        session.add(task)
        session.flush()
        run.task_run_id = task.id
        if frozen:
            run.execution_epoch = 1
            run.task_attempt = checkpoint["progress"]["attempt"]
        session.commit()
        return {
            "flow_id": flow.id,
            "task_id": task.id,
            "run_id": run.id,
            "kind": "validated frozen V2" if frozen else "legacy main/p0",
            "fixture_only": True,
        }


def frozen_scope_history(v2_context):
    """A validated past Xi'an checkpoint, independent of today's enabled city set."""
    from copy import deepcopy
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    from app.services.search_execution_models import ListCheckpoint, RunStats
    from app.services.search_models import digest as plan_digest

    stats = deepcopy(v2_context["final_status"]["flow"]["stats"])
    snapshot_data = stats["snapshot"]
    snapshot_data["cities"] = ["xian"]
    root = snapshot_data["roots"][0]
    root["identity"].update(cityKey="xian", cityCode="101110100")
    parts = urlsplit(root["url"])
    query = dict(parse_qsl(parts.query))
    query["city"] = "101110100"
    root["url"] = urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
    )
    snapshot_data["configDigest"] = plan_digest(
        {
            "selection": {
                k: snapshot_data[k] for k in ("source", "cities", "directions", "preset")
            },
            "roots": snapshot_data["roots"],
            "protocol": snapshot_data["protocol"],
            "jdPolicy": snapshot_data["jdPolicy"],
        }
    )
    stats["settlements"] = {}
    checkpoint = deepcopy(task_of(v2_context["final_status"])["checkpoint"])
    checkpoint["plan"] = root
    return {
        "stats": RunStats.model_validate(stats).model_dump(mode="json"),
        "checkpoint": ListCheckpoint.model_validate(checkpoint).model_dump(mode="json"),
    }


def run_scope_regression(factory, ctx, client, case):
    from app.config_bundle import config_bundle

    assert set(config_bundle().site_scope("boss").cities) == {"hangzhou"}
    ctx["fixtures"] = []
    scope_queries(factory, ctx, "empty", {})
    if case == "S01":
        run_id, legacy_id = manual_scope_capture(client, factory, ctx, "legacy-only")
        ctx["fixtures"].append(attach_scope_history(factory, run_id))
        scope_queries(factory, ctx, "legacy_only", {})
        weekly_run, weekly_id = manual_scope_capture(
            client, factory, ctx, "weekly-legacy-only", city="101210100", label="杭州"
        )
        ctx["fixtures"].append(
            attach_scope_history(factory, weekly_run, legacy_name="weekly_census:synthetic-r2")
        )
        scope_queries(factory, ctx, "legacy_only_both_forms", {})
        ctx["legacy_job_ids"] = [legacy_id, weekly_id]
    elif case == "S02":
        setup = {"requests": ctx["requests"], "utc_baseline": ctx["utc_baseline"]}
        preview, _, status = start(client, factory, setup)
        admission(client, setup, status)
        capture_advance(client, factory, setup, preview, status)
        current_id = setup["after"]["Job"][0]["id"]
        expected = {current_id: {"软件工程师"}}
        scope_queries(factory, ctx, "valid_v2_before_legacy", expected)
        legacy_run, legacy_id = manual_scope_capture(client, factory, ctx, "mixed-legacy")
        ctx["fixtures"].append(attach_scope_history(factory, legacy_run))
        scope_queries(factory, ctx, "valid_v2_plus_legacy", expected)
        weekly_run, weekly_id = manual_scope_capture(
            client, factory, ctx, "mixed-weekly-legacy", city="101210100", label="杭州"
        )
        ctx["fixtures"].append(
            attach_scope_history(factory, weekly_run, legacy_name="weekly_census:synthetic-r2")
        )
        scope_queries(factory, ctx, "valid_v2_plus_both_legacy_forms", expected)
        # A historical V2 frozen Xi'an city is still valid evidence even though
        # today's config enables Hangzhou only. Never add a current-city filter.
        history_run, history_id = manual_scope_capture(client, factory, ctx, "frozen-xian")
        history = frozen_scope_history(setup)
        ctx["fixtures"].append(attach_scope_history(factory, history_run, frozen=history))
        expected[history_id] = {"软件工程师"}
        scope_queries(factory, ctx, "frozen_v2_outside_current_city_plus_legacy", expected)
        ctx.update(
            v2_job_ids=sorted(expected),
            legacy_job_ids=[legacy_id, weekly_id],
            frozen_history=history,
            current_enabled_cities=["hangzhou"],
        )
        # Only the frozen city/query pair authorizes that V2 observation.
        from app.models.job import SearchRun

        with factory() as session:
            run = session.get(SearchRun, history_run)
            run.city_code = "101210100"
            session.commit()
        scope_queries(factory, ctx, "v2_frozen_city_mismatch", {current_id: {"软件工程师"}})
        with factory() as session:
            run = session.get(SearchRun, history_run)
            run.city_code = "101110100"
            run.term = "不匹配的合成词"
            session.commit()
        scope_queries(factory, ctx, "v2_frozen_query_mismatch", {current_id: {"软件工程师"}})
        with factory() as session:
            run = session.get(SearchRun, history_run)
            run.term = "软件工程师"
            session.commit()
        scope_queries(factory, ctx, "restored_frozen_v2_plus_legacy", expected)
    else:
        raise ValueError("Unknown scope regression")
    ctx["legacy_policy"] = "skip when source has no enabled xian; V2 uses frozen city/query"
    ctx["remapped_to_primary"] = False
