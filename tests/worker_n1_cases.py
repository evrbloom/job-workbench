"""Synthetic C cases, loaded only after the child activates the original boundary."""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta

from app.offline_safety import require_database_path

require_database_path()

CASE_NAMES = (
    "identity_stable_id",
    "identity_canonical_url",
    "identity_missing_id_fingerprint",
    "identity_source_isolation",
    "identity_ambiguous_url",
    "capture_duplicate",
    "reparse_unchanged",
    "reparse_history",
    "contract_batch_422",
    "contract_capture_422",
    "contract_queries_404_422",
    "identity_fill_stable_id",
    "identity_batch_atomicity",
    "identity_resolved_url_conflict",
    "freshness_late_observation",
    "salary_thousand_grouping",
    "reparse_write_failures",
    "status_default_cities_dynamic",
)


def payload(ctx, key="one", **changes):
    value = {
        "source": "boss",
        "sourceJobId": "synthetic-c-" + key,
        "url": "https://jobs.example/positions/" + key,
        "title": "软件工程师",
        "company": "纸桥合成实验室",
        "city": "杭州",
        "salaryText": "12-18K",
        "salaryMin": 12,
        "salaryMax": 18,
        "description": "完全虚构的纸桥岗位，维护合成数据库与软件模块。",
        "capturedAt": ctx["utc"].isoformat(),
    }
    value.update(changes)
    return value


def batch(client, value):
    response = client.post("/api/jobs/batch", json={"jobs": [value]})
    assert response.status_code == 200, response.text
    return response.json()


def detail(client, job_id):
    response = client.get(f"/api/jobs/{job_id}")
    assert response.status_code == 200, response.text
    return response.json()


def state(factory):
    from app.models.job import (
        CaptureAnomaly,
        Job,
        JobSnapshot,
        RawResponse,
        ResultBatch,
        SearchObservation,
        SearchRun,
    )
    from sqlalchemy import select

    models = (
        Job,
        JobSnapshot,
        RawResponse,
        SearchObservation,
        ResultBatch,
        SearchRun,
        CaptureAnomaly,
    )
    rows = {}
    with factory() as session:
        for model in models:
            items = []
            for obj in session.scalars(select(model).order_by(model.id)):
                item = {}
                for column in model.__table__.columns:
                    value = getattr(obj, column.key)
                    if hasattr(value, "isoformat"):
                        value = value.isoformat()
                    elif isinstance(value, bytes):
                        value = {"bytes_sha256": hashlib.sha256(value).hexdigest()}
                    item[column.key] = value
                items.append(item)
            rows[model.__name__] = items
    # Round-trip freezes JSON fields rather than retaining live ORM references.
    return json.loads(json.dumps(rows, ensure_ascii=False))


def counts(data):
    return {name: len(rows) for name, rows in data.items()}


def fingerprint(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def only_job(factory):
    data = state(factory)
    assert len(data["Job"]) == 1
    return data["Job"][0]


def identity_stable_id(client, factory, ctx):
    first = payload(ctx, "stable")
    a = batch(client, first)
    job_id = only_job(factory)["id"]
    latest = dict(
        first,
        url="https://jobs.example/positions/moved",
        salaryText="16-24K",
        salaryMin=16,
        salaryMax=24,
    )
    b = batch(client, latest)
    assert a["created"] == b["updated"] == 1
    job = detail(client, job_id)
    assert job["id"] == job_id and job["sourceJobId"] == first["sourceJobId"]
    assert job["canonicalUrl"] == latest["url"] and job["salaryText"] == "16-24K"
    data = state(factory)
    assert len(data["Job"]) == 1 and len(data["JobSnapshot"]) == 2
    assert job["captureCount"] == 2 and data["SearchObservation"] == []
    return {
        "requests": [first, latest],
        "api": [a, b],
        "job": job,
        "counts": counts(data),
        "priority": "existing (source, stable ID) wins before URL lookup",
    }


def identity_canonical_url(client, factory, ctx):
    first = payload(
        ctx,
        "url",
        sourceJobId=None,
        url="https://JOBS.EXAMPLE//positions/canonical/?tracking=first#one",
    )
    second = dict(first, url="https://jobs.example/positions/canonical?tracking=second#two")
    a, b = batch(client, first), batch(client, second)
    job = only_job(factory)
    assert a["created"] == b["unchanged"] == 1
    assert job["source_job_id"] is None
    assert job["canonical_url"] == "https://jobs.example/positions/canonical"
    assert job["capture_count"] == 2
    data = state(factory)
    assert len(data["JobSnapshot"]) == 1 and not data["SearchObservation"]
    return {"requests": [first, second], "api": [a, b], "job": job, "counts": counts(data)}


def identity_missing_id_fingerprint(client, factory, ctx):
    first = payload(ctx, "fingerprint-a", sourceJobId=None)
    second = dict(first, url="https://jobs.example/positions/fingerprint-b")
    a = batch(client, first)
    before = only_job(factory)
    b = batch(client, second)
    after = only_job(factory)
    assert a["created"] == b["unchanged"] == 1
    assert before["id"] == after["id"] and after["source_job_id"] is None
    assert before["fingerprint"] == after["fingerprint"]
    assert after["canonical_url"] == first["url"]  # Missing ID cannot move the strong URL.
    assert after["capture_count"] == 2 and len(state(factory)["JobSnapshot"]) == 1
    return {"requests": [first, second], "api": [a, b], "before": before, "after": after}


def identity_source_isolation(client, factory, ctx):
    first = payload(ctx, "cross-source")
    second = dict(first, source="liepin")
    a, b = batch(client, first), batch(client, second)
    data = state(factory)
    assert a["created"] == b["created"] == 1 and b["total"] == 2
    jobs = data["Job"]
    assert len(jobs) == len(data["JobSnapshot"]) == 2
    assert {j["source"] for j in jobs} == {"boss", "liepin"}
    assert len({j["id"] for j in jobs}) == 2
    assert all(j["source_job_id"] == first["sourceJobId"] and j["capture_count"] == 1 for j in jobs)
    assert not data["SearchObservation"]
    return {"requests": [first, second], "api": [a, b], "jobs": jobs, "counts": counts(data)}


def identity_ambiguous_url(client, factory, ctx):
    first = payload(ctx, "ambiguous", sourceJobId="synthetic-c-original-id")
    second = dict(
        first,
        sourceJobId="synthetic-c-new-id",
        company="另一家合成公司",
        salaryText="30-40K",
        salaryMin=30,
        salaryMax=40,
    )
    seeded = batch(client, first)
    before = state(factory)
    response = client.post("/api/jobs/batch", json={"jobs": [second]})
    after = state(factory)
    assert seeded["created"] == 1
    assert_identity_conflict(response, before["Job"][0], second["sourceJobId"])
    assert before == after
    assert detail(client, before["Job"][0]["id"])["company"] == first["company"]
    return {
        "contract": "JW-ID-01 approved rejection; supersedes C ID05 characterization",
        "requests": [first, second],
        "http_status": response.status_code,
        "response": response.json(),
        "before": before,
        "after": after,
        "before_sha256": fingerprint(before),
        "after_sha256": fingerprint(after),
    }


def capture_payload(ctx, key="capture", salary="12-18K", seq=1):
    return {
        "captures": [
            {
                "source": "boss",
                "endpointKey": "search",
                "method": "GET",
                "path": "/wapi/zpgeek/search/joblist.json",
                "sanitizedParams": {"query": "软件工程师", "city": "101210100", "page": "1"},
                "httpStatus": 200,
                "code": 0,
                "body": {
                    "code": 0,
                    "zpData": {
                        "jobList": [
                            {
                                "encryptJobId": "synthetic-c-" + key,
                                "jobName": "软件工程师",
                                "brandName": "纸桥合成捕获实验室",
                                "cityName": "杭州",
                                "salaryDesc": salary,
                            }
                        ],
                        "hasMore": False,
                        "totalCount": 1,
                    },
                },
                "receivedAt": (ctx["utc"] + timedelta(seconds=seq - 1)).isoformat(),
                "pageUrl": "https://jobs.example/search",
                "pageLoadId": "synthetic-c-page-" + key,
                "seq": seq,
            }
        ]
    }


def post_capture(client, body):
    response = client.post("/api/captures", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def provenance(factory, sent):
    from app.sources.registry import parser_version

    data = state(factory)
    current = parser_version("boss")
    raws = {r["id"]: r for r in data["RawResponse"]}
    batches = {b["id"]: b for b in data["ResultBatch"]}
    runs = {r["id"]: r for r in data["SearchRun"]}
    assert all(
        r["source"] == "boss"
        and r["endpoint_key"] == "search"
        and r["parser_version"] == current
        and r["parse_status"] == "parsed"
        for r in raws.values()
    )
    assert all(j["source"] == "boss" and j["parser_version"] == current for j in data["Job"])
    expected_items = [body["captures"][0]["body"]["zpData"]["jobList"][0] for body in sent]
    assert [s["raw_json"] for s in data["JobSnapshot"]] == expected_items
    assert all(s["parser_version"] == current for s in data["JobSnapshot"])
    for obs in data["SearchObservation"]:
        batch_row = batches[obs["batch_id"]]
        raw = raws[batch_row["raw_response_id"]]
        assert runs[obs["run_id"]]["source"] == raw["source"] == "boss"
        assert obs["run_id"] == batch_row["run_id"]
        assert obs["seen_at"] == raw["received_at"]
    return {"parser_version": current, "counts": counts(data), "facts": data}


def capture_duplicate(client, factory, ctx):
    body = capture_payload(ctx, "duplicate")
    first = post_capture(client, body)
    before = state(factory)
    repeated = post_capture(client, body)
    after = state(factory)
    assert first["stored"] == first["parsed"] == first["jobsCreated"] == 1
    assert repeated["duplicates"] == 1 and repeated["stored"] == repeated["parsed"] == 0
    assert repeated["jobsCreated"] == repeated["jobsUpdated"] == 0
    assert repeated["items"][0]["status"] == "duplicate"
    assert before == after
    assert counts(after) == {
        "Job": 1,
        "JobSnapshot": 1,
        "RawResponse": 1,
        "SearchObservation": 1,
        "ResultBatch": 1,
        "SearchRun": 1,
        "CaptureAnomaly": 0,
    }
    assert after["Job"][0]["capture_count"] == 1
    return {
        "input": body,
        "api": [first, repeated],
        "unchanged_state_sha256": fingerprint(after),
        "provenance": provenance(factory, [body]),
    }


def reparse_unchanged(client, factory, ctx):
    from app.services.capture_ingest import reparse_raw_responses

    body = capture_payload(ctx, "reparse-one")
    post_capture(client, body)
    before = state(factory)
    with factory() as session:
        result = reparse_raw_responses(session, source="boss", since=ctx["utc"])
    after = state(factory)
    assert result == {"selected": 1, "parsed": 1, "partial": 0, "failed": 0}
    assert counts(after) == counts(before)
    assert after["Job"][0]["capture_count"] == before["Job"][0]["capture_count"] == 1
    for name in ("JobSnapshot", "SearchObservation", "RawResponse", "ResultBatch", "SearchRun"):
        assert before[name] == after[name], name
    assert after["Job"][0]["salary_text"] == "12-18K"
    return {
        "input": body,
        "service": result,
        "counts_before": counts(before),
        "counts_after": counts(after),
        "provenance": provenance(factory, [body]),
    }


def reparse_history(client, factory, ctx):
    from app.models.job import RawResponse
    from app.services.capture_ingest import reparse_raw_responses
    from app.sources.registry import parser_version
    from sqlalchemy import select

    old = capture_payload(ctx, "reparse-history")
    latest = capture_payload(ctx, "reparse-history", salary="16-24K", seq=2)
    api = [post_capture(client, old), post_capture(client, latest)]
    before = state(factory)
    assert api[0]["jobsCreated"] == api[1]["jobsUpdated"] == 1
    assert len(before["Job"]) == 1
    assert all(
        len(before[name]) == 2 for name in ("RawResponse", "JobSnapshot", "SearchObservation")
    )
    assert before["Job"][0]["capture_count"] == 2
    # Synthetic metadata-only precondition tests the real parser-version refresh.
    with factory() as session:
        for raw in session.scalars(select(RawResponse)):
            raw.parser_version = "synthetic-stale-v0"
        session.commit()
    with factory() as session:
        result = reparse_raw_responses(session, source="boss")
    after = state(factory)
    assert result == {"selected": 2, "parsed": 2, "partial": 0, "failed": 0}
    assert counts(after) == counts(before)
    assert after["Job"][0]["capture_count"] == 2
    assert after["Job"][0]["id"] == before["Job"][0]["id"]
    assert after["Job"][0]["salary_text"] == "16-24K"
    assert after["Job"][0]["first_seen_at"] == before["Job"][0]["first_seen_at"]
    assert after["Job"][0]["last_seen_at"] == before["Job"][0]["last_seen_at"]
    for name in ("JobSnapshot", "SearchObservation", "ResultBatch", "SearchRun"):
        assert before[name] == after[name], name
    for prior, current in zip(before["RawResponse"], after["RawResponse"], strict=True):
        assert (
            prior["body_gz"] == current["body_gz"]
            and prior["content_hash"] == current["content_hash"]
        )
        assert current["source"] == prior["source"] == "boss"
        assert current["parser_version"] == parser_version("boss")
    return {
        "inputs": [old, latest],
        "api": api,
        "service": result,
        "metadata_precondition": "only RawResponse.parser_version set to synthetic-stale-v0",
        "counts_before": counts(before),
        "counts_after": counts(after),
        "provenance": provenance(factory, [old, latest]),
    }


def contract_batch_422(client, factory, ctx):
    existing = payload(ctx, "protected")
    batch(client, existing)
    before = state(factory)
    invalid = dict(existing, title="")
    response = client.post(
        "/api/jobs/batch", json={"jobs": [dict(existing, salaryText="99-100K"), invalid]}
    )
    assert response.status_code == 422, response.text
    assert any(e["loc"] == ["body", "jobs", 1, "title"] for e in response.json()["detail"])
    assert state(factory) == before
    return {
        "status": 422,
        "errors": response.json(),
        "before_sha256": fingerprint(before),
        "after_sha256": fingerprint(state(factory)),
        "counts": counts(before),
    }


def contract_capture_422(client, factory, ctx):
    batch(client, payload(ctx, "protected-capture"))
    before = state(factory)
    valid = capture_payload(ctx, "schema-reject")["captures"][0]
    response = client.post("/api/captures", json={"captures": [valid, dict(valid, seq=0)]})
    assert response.status_code == 422, response.text
    assert any(e["loc"] == ["body", "captures", 1, "seq"] for e in response.json()["detail"])
    assert state(factory) == before
    return {
        "status": 422,
        "errors": response.json(),
        "before_sha256": fingerprint(before),
        "after_sha256": fingerprint(state(factory)),
        "counts": counts(before),
    }


def contract_queries_404_422(client, factory, ctx):
    from sqlalchemy import event

    batch(client, payload(ctx, "queries", salaryText="16-24K", salaryMin=16, salaryMax=24))
    before = state(factory)
    writes = []

    def sql_seen(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "SAVEPOINT")):
            writes.append(statement.split()[0])

    engine = factory.kw["bind"]
    event.listen(engine, "before_cursor_execute", sql_seen)
    try:
        missing = client.get("/api/jobs/99999999")
        invalid = client.get("/api/dashboard/jobs", params={"view": "not-a-view"})
        bad_csv = client.get("/api/dashboard/jobs.csv", params={"priority": "unknown"})
        legal = client.get(
            "/api/dashboard/jobs", params={"view": "all", "salaryMin": 18, "salaryMax": 20}
        )
        reversed_range = client.get(
            "/api/dashboard/jobs", params={"view": "all", "salaryMin": 20, "salaryMax": 18}
        )
    finally:
        event.remove(engine, "before_cursor_execute", sql_seen)
    assert [missing.status_code, invalid.status_code, bad_csv.status_code] == [404, 422, 422]
    assert legal.status_code == reversed_range.status_code == 200
    assert legal.json()["total"] == reversed_range.json()["total"] == 1
    assert (
        legal.json()["items"][0]["id"]
        == reversed_range.json()["items"][0]["id"]
        == before["Job"][0]["id"]
    )
    assert not writes and state(factory) == before
    return {
        "statuses": [404, 422, 422, 200, 200],
        "legal_18_20": legal.json(),
        "existing_reversed_20_18": reversed_range.json(),
        "sql_writes": writes,
        "before_sha256": fingerprint(before),
        "after_sha256": fingerprint(state(factory)),
    }


def assert_identity_conflict(response, existing, incoming_id):
    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": {
            "code": "job_identity_conflict",
            "source": existing["source"],
            "existingJobId": existing["id"],
            "existingSourceJobId": existing["source_job_id"],
            "incomingSourceJobId": incoming_id,
        }
    }


def identity_fill_stable_id(client, factory, ctx):
    first = payload(ctx, "fill-id", sourceJobId=None)
    second = dict(first, sourceJobId="synthetic-id-filled")
    a = batch(client, first)
    before = state(factory)
    b = batch(client, second)
    after = state(factory)
    assert before["Job"][0]["source_job_id"] is None
    assert a["created"] == b["updated"] == 1
    assert len(after["Job"]) == 1 and len(after["JobSnapshot"]) == 2
    job = after["Job"][0]
    assert job["id"] == before["Job"][0]["id"]
    assert job["source_job_id"] == second["sourceJobId"] and job["capture_count"] == 2
    assert job["canonical_url"] == before["Job"][0]["canonical_url"]
    assert not after["SearchObservation"]
    c = batch(client, first)
    missing_id = state(factory)
    assert c["unchanged"] == 1
    assert len(missing_id["Job"]) == 1 and len(missing_id["JobSnapshot"]) == 2
    assert missing_id["Job"][0]["id"] == job["id"]
    assert missing_id["Job"][0]["source_job_id"] == second["sourceJobId"]
    assert missing_id["Job"][0]["capture_count"] == 3
    assert not missing_id["SearchObservation"]
    return {
        "requests": [first, second, first],
        "api": [a, b, c],
        "before": before,
        "after_fill": after,
        "after_missing_id_fallback": missing_id,
    }


def identity_batch_atomicity(client, factory, ctx):
    from sqlalchemy import event

    target = payload(ctx, "atomic-target", sourceJobId="synthetic-id-target")
    other = payload(ctx, "atomic-other", company="合成公司乙")
    batch(client, target)
    batch(client, other)
    before = state(factory)
    updated = dict(other, company="更新但应回滚", salaryText="20-28K", salaryMin=20, salaryMax=28)
    new = payload(ctx, "atomic-new", company="新建但应回滚")
    conflict = dict(
        target,
        sourceJobId="synthetic-id-conflict",
        company="冲突公司",
        salaryText="30-40K",
        salaryMin=30,
        salaryMax=40,
    )
    statements = []
    rollbacks = []
    commits = []
    with factory() as session:
        engine = session.get_bind()

    def on_sql(conn, cursor, statement, parameters, context, executemany):
        kind = statement.lstrip().split(None, 1)[0].upper()
        if kind in {"INSERT", "UPDATE", "DELETE"}:
            statements.append(kind)

    def on_rollback(conn):
        rollbacks.append("ROLLBACK")

    def on_commit(conn):
        commits.append("COMMIT")

    event.listen(engine, "before_cursor_execute", on_sql)
    event.listen(engine, "rollback", on_rollback)
    event.listen(engine, "commit", on_commit)
    try:
        response = client.post("/api/jobs/batch", json={"jobs": [updated, new, conflict]})
    finally:
        event.remove(engine, "before_cursor_execute", on_sql)
        event.remove(engine, "rollback", on_rollback)
        event.remove(engine, "commit", on_commit)
    after = state(factory)
    existing = next(j for j in before["Job"] if j["source_job_id"] == target["sourceJobId"])
    assert_identity_conflict(response, existing, conflict["sourceJobId"])
    assert "INSERT" in statements and "UPDATE" in statements
    assert rollbacks and not commits
    assert before == after
    assert len(after["Job"]) == len(after["JobSnapshot"]) == 2
    assert all(j["capture_count"] == 1 for j in after["Job"])
    return {
        "requests": [updated, new, conflict],
        "http_status": response.status_code,
        "response": response.json(),
        "real_transaction_events": {
            "writes": statements,
            "rollbacks": rollbacks,
            "commits": commits,
        },
        "before": before,
        "after": after,
        "before_sha256": fingerprint(before),
        "after_sha256": fingerprint(after),
    }


def identity_resolved_url_conflict(client, factory, ctx):
    from app.services.dedup import source_job_id_from_url

    first = payload(
        ctx,
        "resolved-conflict",
        sourceJobId="synthetic-id-original",
        url="https://jobs.example/job_detail/synthetic-id-from-url.html",
    )
    batch(client, first)
    before = state(factory)
    second = dict(
        first,
        sourceJobId=None,
        company="另一个合成公司",
        salaryText="30-40K",
        salaryMin=30,
        salaryMax=40,
    )
    resolved = source_job_id_from_url("boss", first["url"])
    assert resolved == "synthetic-id-from-url"
    response = client.post("/api/jobs/batch", json={"jobs": [second]})
    after = state(factory)
    assert_identity_conflict(response, before["Job"][0], resolved)
    assert before == after
    return {
        "requests": [first, second],
        "resolved_id": resolved,
        "http_status": response.status_code,
        "response": response.json(),
        "before": before,
        "after": after,
    }


def freshness_late_observation(client, factory, ctx):
    from datetime import UTC, datetime

    t1 = ctx["utc"] - timedelta(days=10)
    t2 = ctx["utc"]
    t_late = t2 - timedelta(days=5)

    # 1. Forward order: older low salary -> newer high salary updates entity & writes diff snapshot.
    first = payload(
        ctx,
        "freshness",
        salaryText="15-20K",
        salaryMin=15,
        salaryMax=20,
        capturedAt=t1.isoformat(),
    )
    newer = payload(
        ctx,
        "freshness",
        salaryText="25-35K",
        salaryMin=25,
        salaryMax=35,
        capturedAt=t2.isoformat(),
    )
    r_create = batch(client, first)
    r_forward = batch(client, newer)
    assert r_create["created"] == 1 and r_forward["updated"] == 1
    after_forward = state(factory)
    assert len(after_forward["Job"]) == 1 and len(after_forward["JobSnapshot"]) == 2
    assert after_forward["Job"][0]["salary_text"] == "25-35K"

    # 2. Out-of-order late observation (5 days older than last_seen_at): must NOT regress core facts.
    late = payload(
        ctx,
        "freshness",
        salaryText="12-18K",
        salaryMin=12,
        salaryMax=18,
        capturedAt=t_late.isoformat(),
    )
    r_late = batch(client, late)
    after_late = state(factory)
    assert r_late == {"received": 1, "created": 0, "updated": 0, "unchanged": 1, "total": 1}
    job = after_late["Job"][0]
    assert (job["salary_text"], job["salary_min"], job["salary_max"]) == ("25-35K", 25.0, 35.0)
    assert len(after_late["JobSnapshot"]) == 2
    assert job["capture_count"] == 3
    assert datetime.fromisoformat(job["last_seen_at"]).replace(tzinfo=UTC) == t2.astimezone(UTC)
    assert datetime.fromisoformat(job["first_seen_at"]).replace(tzinfo=UTC) == t1.astimezone(UTC)

    # Also test late observation earlier than first_seen_at expands first_seen_at backward cleanly.
    t_earliest = t1 - timedelta(days=2)
    r_earliest = batch(
        client,
        payload(
            ctx,
            "freshness",
            salaryText="10-12K",
            salaryMin=10,
            salaryMax=12,
            capturedAt=t_earliest.isoformat(),
        ),
    )
    assert r_earliest["unchanged"] == 1 and r_earliest["updated"] == 0
    after_earliest = state(factory)
    assert after_earliest["Job"][0]["salary_text"] == "25-35K"
    assert datetime.fromisoformat(after_earliest["Job"][0]["first_seen_at"]).replace(
        tzinfo=UTC
    ) == t_earliest.astimezone(UTC)
    assert len(after_earliest["JobSnapshot"]) == 2

    # 3. Same timestamp with changed salary: updates normally.
    same_ts_change = payload(
        ctx,
        "freshness",
        salaryText="28-38K",
        salaryMin=28,
        salaryMax=38,
        capturedAt=t2.isoformat(),
    )
    r_same_ts = batch(client, same_ts_change)
    after_same_ts = state(factory)
    assert r_same_ts["updated"] == 1
    assert after_same_ts["Job"][0]["salary_text"] == "28-38K"
    assert len(after_same_ts["JobSnapshot"]) == 3

    # 4. Exact duplicate at same timestamp: unchanged, no extra snapshot.
    r_dup = batch(client, same_ts_change)
    after_dup = state(factory)
    assert r_dup["unchanged"] == 1 and r_dup["updated"] == 0
    assert len(after_dup["JobSnapshot"]) == 3

    # 5. Late capture via /api/captures also refuses to overwrite newer entity salary.
    cap_new = capture_payload(ctx, "freshness-cap", salary="25-35K", seq=1)
    cap_new["captures"][0]["receivedAt"] = t2.isoformat()
    cap_old = capture_payload(ctx, "freshness-cap", salary="12-18K", seq=2)
    cap_old["captures"][0]["receivedAt"] = t_late.isoformat()
    post_capture(client, cap_new)
    post_capture(client, cap_old)
    cap_job = next(
        j for j in state(factory)["Job"] if j["source_job_id"] == "synthetic-c-freshness-cap"
    )
    assert (cap_job["salary_text"], cap_job["salary_min"], cap_job["salary_max"]) == (
        "25-35K",
        25.0,
        35.0,
    )
    assert datetime.fromisoformat(cap_job["first_seen_at"]).replace(
        tzinfo=UTC
    ) == t_late.astimezone(UTC)
    assert datetime.fromisoformat(cap_job["last_seen_at"]).replace(tzinfo=UTC) == t2.astimezone(UTC)

    return {
        "api": [r_create, r_forward, r_late, r_earliest, r_same_ts, r_dup],
        "batch_final_salary": after_dup["Job"][0]["salary_text"],
        "capture_final_salary": cap_job["salary_text"],
    }


def salary_thousand_grouping(client, factory, ctx):
    from app.services.salary import parse_salary

    positive_cases = [
        ("15000-20000元/月", (15.0, 20.0, None)),
        ("15,000-20,000元/月", (15.0, 20.0, None)),
        ("15,000 - 20,000 元/月", (15.0, 20.0, None)),
        ("15 - 20K", (15.0, 20.0, None)),
        ("15,000元/月", (15.0, 15.0, None)),
        ("1,500-2,000元/天", (32.62, 43.5, None)),
        ("15,000.5-20,000.5元/月", (15.0, 20.0, None)),
        ("12-18K·14薪", (12.0, 18.0, 14)),
        ("8千-1.2万/月", (8.0, 12.0, None)),
        ("年薪20-30万", (16.67, 25.0, None)),
    ]
    for raw, expected in positive_cases:
        text_out, lo, hi, months = parse_salary(raw)
        assert (text_out, lo, hi, months) == (raw, *expected), (
            raw,
            (text_out, lo, hi, months),
            expected,
        )

    negative_cases = [
        "15,00-20,000元/月",
        "1,2345-2,0000元/月",
        "15,000-20,000",
        "20-15K",
        "10-20-30K",
        "面议",
        "$5,000-$8,000/month",
        "月薪约15,000元+期权",
    ]
    for raw in negative_cases:
        text_out, lo, hi, _months = parse_salary(raw)
        assert text_out == raw and lo is None and hi is None, (raw, (text_out, lo, hi))

    # End-to-end capture persistence with comma-grouped monthly salary.
    cap = capture_payload(ctx, "salary-comma", salary="15,000-20,000元/月", seq=1)
    post_capture(client, cap)
    job = only_job(factory)
    assert (job["salary_text"], job["salary_min"], job["salary_max"]) == (
        "15,000-20,000元/月",
        15.0,
        20.0,
    )
    return {
        "positive_checked": len(positive_cases),
        "negative_checked": len(negative_cases),
        "persisted_salary": [job["salary_text"], job["salary_min"], job["salary_max"]],
    }


def reparse_write_failures(client, factory, ctx):
    from unittest.mock import patch

    from app.models.job import CaptureAnomaly, RawResponse
    from app.services import capture_ingest as ci
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError

    two_items = {
        "captures": [
            {
                "source": "boss",
                "endpointKey": "search",
                "method": "GET",
                "path": "/wapi/zpgeek/search/joblist.json",
                "sanitizedParams": {"query": "软件工程师", "city": "101210100", "page": "1"},
                "httpStatus": 200,
                "code": 0,
                "body": {
                    "code": 0,
                    "zpData": {
                        "jobList": [
                            {
                                "encryptJobId": "synthetic-c-rep-ok",
                                "jobName": "软件工程师",
                                "brandName": "合成重解析甲",
                                "cityName": "杭州",
                                "salaryDesc": "15-20K",
                            },
                            {
                                "encryptJobId": "synthetic-c-rep-bad",
                                "jobName": "软件工程师",
                                "brandName": "合成重解析乙",
                                "cityName": "杭州",
                                "salaryDesc": "15-20K",
                            },
                        ],
                        "hasMore": False,
                        "totalCount": 2,
                    },
                },
                "receivedAt": ctx["utc"].isoformat(),
                "pageUrl": "https://jobs.example/search",
                "pageLoadId": "synthetic-c-reparse-wf",
                "seq": 1,
            }
        ]
    }
    initial = post_capture(client, two_items)
    assert initial["parsed"] == 1 and initial["jobsCreated"] == 2

    orig_upsert = ci._upsert_job

    def fail_second(session, source, parsed, observed_at, *, reparse):
        if parsed.source_job_id == "synthetic-c-rep-bad":
            raise IntegrityError("INSERT", {}, Exception("synthetic second-item write failure"))
        return orig_upsert(session, source, parsed, observed_at, reparse=reparse)

    # 1. Reparse 1 good + 1 bad -> partial, preserving position 2 in parse_error & CaptureAnomaly.
    with patch.object(ci, "_upsert_job", side_effect=fail_second), factory() as session:
        rep_partial = ci.reparse_raw_responses(session, source="boss")
    assert rep_partial == {"selected": 1, "parsed": 0, "partial": 1, "failed": 0}, rep_partial
    with factory() as session:
        raw = session.scalar(select(RawResponse))
        assert raw.parse_status == "partial" and "pos 2" in (raw.parse_error or "")
        anomalies = list(
            session.scalars(
                select(CaptureAnomaly).where(CaptureAnomaly.kind == "item_write_failed")
            )
        )
        assert len(anomalies) == 1 and json.loads(anomalies[0].detail)["position"] == 2

    # 2. Reparse 2/2 all bad -> failed, preserving positions 1 and 2.
    def fail_all(session, source, parsed, observed_at, *, reparse):
        raise IntegrityError("INSERT", {}, Exception("synthetic all-items write failure"))

    with patch.object(ci, "_upsert_job", side_effect=fail_all), factory() as session:
        rep_failed = ci.reparse_raw_responses(session, source="boss")
    assert rep_failed == {"selected": 1, "parsed": 0, "partial": 0, "failed": 1}, rep_failed
    with factory() as session:
        raw = session.scalar(select(RawResponse))
        assert raw.parse_status == "failed"
        assert "pos 1" in (raw.parse_error or "") and "pos 2" in (raw.parse_error or "")

    # 3. Initial ingest where all items fail -> failed=1, partial=0, parsed=0.
    all_bad_ingest = {
        "captures": [
            {
                **two_items["captures"][0],
                "pageLoadId": "synthetic-c-ingest-all-bad",
                "seq": 2,
            }
        ]
    }
    with patch.object(ci, "_upsert_job", side_effect=fail_all):
        ingest_failed = post_capture(client, all_bad_ingest)
    assert ingest_failed["failed"] == 1 and ingest_failed["partial"] == 0
    assert ingest_failed["parsed"] == 0 and ingest_failed["items"][0]["status"] == "failed"

    return {
        "reparse_partial": rep_partial,
        "reparse_failed": rep_failed,
        "ingest_all_bad": {
            k: ingest_failed[k] for k in ("parsed", "partial", "failed", "jobsCreated")
        },
    }


def status_default_cities_dynamic(client, factory, ctx):
    import shutil
    from pathlib import Path
    from unittest.mock import patch

    from app.config_bundle import load_config_bundle

    # 1. Default Hangzhou example bundle returns defaultCities == ["hangzhou"].
    default_resp = client.get("/api/flows/current", params={"source": "boss"})
    assert default_resp.status_code == 200, default_resp.text
    default_opts = default_resp.json()["selectionOptions"]
    assert default_opts["defaultCities"] == ["hangzhou"], default_opts
    assert [c["key"] for c in default_opts["cities"]] == ["hangzhou"]

    # 2. Second synthetic dual-city bundle (primary_city = "suzhou", secondary = "hangzhou")
    # validated through the real load_config_bundle() + guardrails.toml SHA-256 check.
    root = Path(__file__).resolve().parents[1]
    custom_dir = ctx["run_dir"] / "custom-city-config"
    shutil.copytree(root / "backend/config", custom_dir)

    templates_path = custom_dir / "policy_templates.toml"
    templates_text = templates_path.read_text()
    assert 'primary_city = "hangzhou"' in templates_text
    templates_text = templates_text.replace(
        'primary_city = "hangzhou"', 'primary_city = "suzhou"', 1
    ).replace(
        '[templates.scope.demo.cities.hangzhou]\nlabel = "杭州"\naliases = ["杭州"]\n',
        '[templates.scope.demo.cities.hangzhou]\nlabel = "杭州"\naliases = ["杭州"]\n'
        '[templates.scope.demo.cities.suzhou]\nlabel = "苏州"\naliases = ["苏州"]\n',
        1,
    )
    templates_path.write_text(templates_text)

    sites_path = custom_dir / "sites.toml"
    sites_text = sites_path.read_text()
    sites_text = sites_text.replace(
        "[sites.boss.cities.hangzhou]\n",
        "[sites.boss.cities.hangzhou]\n[sites.boss.cities.suzhou]\n",
        1,
    ).replace(
        "[sites.liepin.cities.hangzhou]\n",
        "[sites.liepin.cities.hangzhou]\n[sites.liepin.cities.suzhou]\n",
        1,
    )
    sites_path.write_text(sites_text)

    custom_bundle = load_config_bundle(custom_dir, decisions_path=root / "docs/decisions.md")
    with patch("app.api.search_execution.config_bundle", return_value=custom_bundle):
        custom_resp = client.get("/api/flows/current", params={"source": "boss"})
    assert custom_resp.status_code == 200, custom_resp.text
    custom_opts = custom_resp.json()["selectionOptions"]
    assert custom_opts["defaultCities"] == ["suzhou"], custom_opts
    assert {c["key"] for c in custom_opts["cities"]} == {"hangzhou", "suzhou"}
    return {
        "default_bundle_default_cities": default_opts["defaultCities"],
        "custom_bundle_default_cities": custom_opts["defaultCities"],
        "custom_bundle_cities": [c["key"] for c in custom_opts["cities"]],
    }
