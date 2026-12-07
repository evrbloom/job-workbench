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
