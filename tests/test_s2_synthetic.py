"""Invented S2 fixtures; only scripts/offline_demo.py enumerates these cases."""

from __future__ import annotations

import csv
import io
import json
import logging
from datetime import timedelta
from unittest.mock import patch

from app.models.job import (
    CaptureAnomaly,
    Job,
    JobSnapshot,
    RawResponse,
    ResultBatch,
    SearchObservation,
    SearchRun,
)
from app.offline_safety import require_database_path
from sqlalchemy import func, select

require_database_path()
SCENARIOS = {
    "normal": ("test_normal_import_changes", "test_normal_dashboard_rules", "test_normal_csv"),
    "filters": ("test_views_and_filters",),
    "rule_failure": ("test_rule_failure_clears_scores",),
    "partial_capture": ("test_capture_partial_positions",),
    "csv_edges": ("test_csv_formula_and_escaping",),
}


def save(ctx, name, value):
    (ctx["run_dir"] / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def job_input(ctx, key="main", **changes):
    # Every word below is authored here. URLs are identifiers, never requested.
    value = {
        "source": "boss",
        "sourceJobId": "synthetic-s2-" + key,
        "url": "https://jobs.example/positions/synthetic-s2-" + key,
        "title": "软件工程师",
        "company": "云纸合成工坊" + key,
        "city": "杭州",
        "salaryText": "12-18K",
        "salaryMin": 12,
        "salaryMax": 18,
        "experience": "1-3年",
        "capturedAt": ctx["utc"].isoformat(),
        "description": "完全虚构的离线岗位。为纸片城维护数据库和软件模块。",
        "responsibilities": "维护数据库。\n设计软件工程师练习使用的合成模块。",
        "requirements": "理解数据库事务，愿意编写合成技术说明。",
    }
    value.update(changes)
    return value


def post_job(client, value):
    response = client.post("/api/jobs/batch", json={"jobs": [value]})
    assert response.status_code == 200, response.text
    return response.json()


def get_dashboard(client, **params):
    response = client.get("/api/dashboard/jobs", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def counts(factory):
    with factory() as session:
        return {
            name: session.scalar(select(func.count()).select_from(model))
            for name, model in [
                ("jobs", Job),
                ("snapshots", JobSnapshot),
                ("observations", SearchObservation),
            ]
        }


def test_normal_import_changes(client, factory, ctx):
    assert counts(factory) == {"jobs": 0, "snapshots": 0, "observations": 0}
    payload = job_input(ctx)
    save(ctx, "normal-input.json", payload)
    first = post_job(client, payload)
    assert first == {"received": 1, "created": 1, "updated": 0, "unchanged": 0, "total": 1}
    with factory() as session:
        stable_id = session.scalar(select(Job.id))
    repeat = post_job(client, payload)
    assert repeat == {"received": 1, "created": 0, "updated": 0, "unchanged": 1, "total": 1}
    with factory() as session:
        assert session.scalar(select(Job.id)) == stable_id
        assert session.scalar(select(func.count()).select_from(JobSnapshot)) == 1
    latest = dict(payload, salaryText="16-24K", salaryMin=16, salaryMax=24)
    updated = post_job(client, latest)
    assert updated == {"received": 1, "created": 0, "updated": 1, "unchanged": 0, "total": 1}
    with factory() as session:
        job = session.get(Job, stable_id)
        assert job.capture_count == 3 and job.source_job_id == payload["sourceJobId"]
        assert (job.salary_text, job.salary_min, job.salary_max) == ("16-24K", 16, 24)
        snapshots = list(session.scalars(select(JobSnapshot).order_by(JobSnapshot.id)))
        assert len(snapshots) == 2 and all(s.job_id == stable_id for s in snapshots)
        assert snapshots[0].changed_fields == []
        change = snapshots[1]
        assert set(change.changed_fields) == {"salary_text", "salary_min", "salary_max"}
        assert change.old_values_json == {
            "salary_text": "12-18K",
            "salary_min": 12,
            "salary_max": 18,
        }
        assert change.new_values_json == {
            "salary_text": "16-24K",
            "salary_min": 16,
            "salary_max": 24,
        }
        changes = {
            "fields": change.changed_fields,
            "old": change.old_values_json,
            "new": change.new_values_json,
        }
    assert counts(factory) == {"jobs": 1, "snapshots": 2, "observations": 0}
    ctx.update(stable_id=stable_id, latest=latest)
    result = {
        "stable_job_id": stable_id,
        "source_job_id": payload["sourceJobId"],
        "first": first,
        "repeat": repeat,
        "updated": updated,
        "changes": changes,
        "final": {**counts(factory), "captureCount": 3},
    }
    save(ctx, "normal-summary.json", result)
    return result


def test_normal_dashboard_rules(client, factory, ctx):
    assert get_dashboard(client)["total"] == get_dashboard(client, view="plan")["total"] == 0
    params = {
        "view": "all",
        "days": 14,
        "q": "纸片城",
        "location": "hangzhou",
        "band": "H",
        "salaryMin": 20,
        "salaryMax": 18,
        "source": "boss",
        "hasJd": True,
    }
    data = get_dashboard(client, **params)
    assert data["total"] == 1
    item = data["items"][0]
    assert item["id"] == ctx["stable_id"]
    assert (item["salaryText"], item["salaryMin"], item["salaryMax"]) == ("16-24K", 16, 24)
    assert item["ruleVersion"] == item["matchRuleVersion"] == "demo-s1-v1"
    assert (item["matchBand"], item["matchDirection"], item["matchScore"]) == ("H", "software", 100)
    assert item["matchedTerms"] == item["priorities"] == []
    reasons = item["matchReasons"]
    assert reasons and any(
        r["code"] == "demo.title.software" and r["field"] == "title" for r in reasons
    )
    positions = []
    for reason in reasons:
        assert reason["message"] and reason["terms"]
        field = reason["field"]
        assert field in ("title", "description", "responsibilities", "requirements"), reason
        text = ctx["latest"][field]
        for term in reason["terms"]:
            offset = text.casefold().find(term.casefold())
            assert offset >= 0, (reason, text)
            positions.append(
                {
                    "term": term,
                    "field": field,
                    "offset": offset,
                    "section": reason["section"],
                    "paragraphIndex": reason["paragraphIndex"],
                }
            )
    assert counts(factory)["observations"] == 0
    ctx.update(params=params, dashboard=data)
    save(ctx, "dashboard.json", data)
    result = {"rules": reasons, "input_positions": positions, "no_fabricated_observations": True}
    save(ctx, "rule-explanation.json", result)
    return result


CSV_FIELDS = [
    ("站点", "source"),
    ("职位", "title"),
    ("公司", "company"),
    ("匹配档", "matchBand"),
    ("方向", "matchDirectionLabel"),
    ("分数", "matchScore"),
    ("薪资", "salaryText"),
    ("城市", "city"),
    ("经验", "experience"),
    ("首次出现", "firstSeenAt"),
    ("最近出现", "lastSeenAt"),
    ("详情链接", "canonicalUrl"),
    ("岗位ID", "id"),
    ("分类规则版本", "ruleVersion"),
    ("匹配规则版本", "matchRuleVersion"),
]


def csv_read(client, params):
    response = client.get("/api/dashboard/jobs.csv", params=params)
    assert response.status_code == 200, response.text
    assert response.content.startswith(b"\xef\xbb\xbf")
    assert response.headers["content-type"].startswith("text/csv")
    return response.content, list(
        csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"), newline=""))
    )


def test_normal_csv(client, factory, ctx):
    content, rows = csv_read(client, ctx["params"])
    assert len(rows) == 1
    row, item = rows[0], ctx["dashboard"]["items"][0]
    for header, field in CSV_FIELDS:
        assert row[header] == (str(item[field]) if item[field] is not None else ""), (
            header,
            row,
            item,
        )
    assert row["计划词"] == ";".join(item["matchedTerms"]) == ""
    assert row["层级"] == ";".join(item["priorities"]) == ""
    assert json.loads(row["匹配解释"]) == item["matchReasons"]
    assert set(row) == {h for h, _ in CSV_FIELDS} | {"计划词", "层级", "匹配解释"}
    (ctx["run_dir"] / "normal.csv").write_bytes(content)
    assert counts(factory) == {"jobs": 1, "snapshots": 2, "observations": 0}
    with factory() as session:
        final_capture_count = session.get(Job, ctx["stable_id"]).capture_count
        assert final_capture_count == 3
    result = {
        "bom_hex": content[:3].hex(),
        "parser": "csv.DictReader",
        "rows": rows,
        "same_database_job_id": ctx["stable_id"],
        "same_filters": ctx["params"],
        "compared_columns": len(row),
        "final": {**counts(factory), "captureCount": final_capture_count},
    }
    save(ctx, "csv-readback.json", result)
    return result


def search_item(key):
    return {
        "encryptJobId": "synthetic-s2-" + key,
        "jobName": "软件工程师",
        "brandName": "合成搜索工坊" + key,
        "cityName": "杭州",
        "salaryDesc": "12-18K",
        "jobExperience": "1-3年",
    }


def capture(client, ctx, items, term="软件工程师", key="capture", when=None):
    payload = {
        "captures": [
            {
                "source": "boss",
                "endpointKey": "search",
                "method": "GET",
                "path": "/wapi/zpgeek/search/joblist.json",
                "sanitizedParams": {"query": term, "city": "101210100", "page": "1"},
                "httpStatus": 200,
                "code": 0,
                "body": {
                    "code": 0,
                    "zpData": {"jobList": items, "hasMore": False, "totalCount": len(items)},
                },
                "receivedAt": (when or ctx["utc"]).isoformat(),
                "pageUrl": "https://jobs.example/search",
                "pageLoadId": "synthetic-s2-" + key,
                "seq": 1,
            }
        ]
    }
    response = client.post("/api/captures", json=payload)
    assert response.status_code == 200, response.text
    return payload, response.json()


def test_views_and_filters(client, factory, ctx):
    post_job(client, job_input(ctx, "batch"))
    post_job(
        client, job_input(ctx, "old", capturedAt=(ctx["utc"] - timedelta(days=30)).isoformat())
    )
    capture(client, ctx, [search_item("planned")], key="planned")
    capture(client, ctx, [search_item("unplanned")], term="从零虚构词", key="unplanned")
    capture(
        client,
        ctx,
        [search_item("staleplan")],
        key="staleplan",
        when=ctx["utc"] - timedelta(days=30),
    )
    post_job(client, job_input(ctx, "staleplan"))
    with factory() as session:
        ids = {
            job.source_job_id.removeprefix("synthetic-s2-"): job.id
            for job in session.scalars(select(Job))
        }

    def expected(*keys):
        return sorted(ids[k] for k in keys)

    checks = []
    # Every row checks Dashboard AND CSV with identical filters, including negatives.
    matrix = [
        ({}, expected("planned")),
        ({"view": "plan"}, expected("planned")),
        ({"view": "all"}, expected("batch", "planned", "unplanned", "staleplan")),
        (
            {"view": "all", "days": 60},
            expected("batch", "old", "planned", "unplanned", "staleplan"),
        ),
    ]
    for view in ("all", "plan"):
        base = (
            expected("planned")
            if view == "plan"
            else expected("batch", "planned", "unplanned", "staleplan")
        )
        matrix += [
            ({"view": view, **p}, wanted)
            for p, wanted in [
                ({"q": "软件工程师"}, base),
                ({"q": "不存在的虚构标记"}, []),
                ({"location": "hangzhou"}, base),
                ({"location": "remote"}, []),
                ({"band": "H"}, base),
                ({"band": "excluded"}, []),
                ({"source": "boss"}, base),
                ({"source": "liepin"}, []),
                ({"priority": "p0"}, expected("planned")),
                ({"priority": "p1"}, []),
                ({"salaryMin": 17}, base),
                ({"salaryMin": 30}, []),
                ({"salaryMax": 13}, base),
                ({"salaryMax": 5}, []),
                ({"experienceMin": 2, "experienceMax": 2}, base),
                ({"experienceMin": 8}, []),
                ({"experienceMax": 0}, []),
                ({"outsourcing": "none"}, base),
                ({"outsourcing": "confirmed"}, []),
                ({"hasJd": True}, [] if view == "plan" else expected("batch", "staleplan")),
                (
                    {"hasJd": False},
                    expected("planned") if view == "plan" else expected("planned", "unplanned"),
                ),
                (
                    {"new_this_week": True},
                    expected("planned")
                    if view == "plan"
                    else expected("batch", "planned", "unplanned"),
                ),
            ]
        ]
    for params, wanted in matrix:
        data = get_dashboard(client, **params)
        actual = sorted(i["id"] for i in data["items"])
        assert actual == wanted and data["total"] == len(wanted), (params, actual, wanted)
        _, rows = csv_read(client, params)
        assert sorted(int(r["岗位ID"]) for r in rows) == wanted, params
        checks.append(
            {
                "params": params,
                "expected_ids": wanted,
                "dashboard_ids": actual,
                "csv_ids": [int(r["岗位ID"]) for r in rows],
            }
        )
    all_items = get_dashboard(client, view="all")["items"]
    assert all_items[0]["id"] == ids["planned"]  # empty priorities sort safely after p0
    for item in all_items:
        assert item["matchedTerms"] == (["软件工程师"] if item["id"] == ids["planned"] else [])
        assert item["priorities"] == (["p0"] if item["id"] == ids["planned"] else [])
    for path in ("/api/dashboard/jobs", "/api/dashboard/jobs.csv"):
        for invalid in (
            {"view": "invalid"},
            {"view": "all", "priority": "unknown"},
            {"view": "all", "location": "unknown"},
        ):
            assert client.get(path, params=invalid).status_code == 422
    page = get_dashboard(client, view="all", limit=1, page=2)
    assert page["items"][0]["id"] == all_items[1]["id"] and page["total"] == 4
    assert counts(factory)["observations"] == 3  # only the three genuine captures
    save(ctx, "filters.json", checks)
    return {
        "matrix": checks,
        "invalid_requests_rejected": 6,
        "pagination": page,
        "real_observations_only": 3,
    }


def test_rule_failure_clears_scores(client, factory, ctx):
    first = post_job(client, job_input(ctx, "existing"))
    before = get_dashboard(client, view="all")["items"][0]
    assert before["matchScore"] == 100 and before["matchBand"] == "H"
    messages = []

    class Handler(logging.Handler):
        def emit(self, record):
            messages.append(record.getMessage())

    logger = logging.getLogger("job_hunter.services.match_score")
    handler = Handler()
    logger.addHandler(handler)
    try:
        with patch(
            "app.services.match_score.score_job",
            side_effect=RuntimeError("synthetic rule computation failure"),
        ) as failed:
            update = post_job(
                client, job_input(ctx, "existing", salaryText="18-26K", salaryMin=18, salaryMax=26)
            )
            new = post_job(client, job_input(ctx, "new-failure"))
            assert failed.call_count == 2
    finally:
        logger.removeHandler(handler)
    assert update["updated"] == new["created"] == 1
    data = get_dashboard(client, view="all")
    assert data["total"] == 2
    for item in data["items"]:
        for field in (
            "matchBand",
            "matchDirection",
            "matchScore",
            "matchReasons",
            "matchRuleVersion",
        ):
            assert item[field] is None, (field, item)
    with factory() as session:
        for job in session.scalars(select(Job)):
            assert job.match_reasons_json is None and job.match_score is None
    assert messages.count("match_score.failed") == 2
    result = {
        "injected_at": "score_job only; real batch/service/persistence path",
        "before": before,
        "first": first,
        "update": update,
        "new": new,
        "after": data,
        "error_events": messages,
        "retained_old_score": False,
    }
    save(ctx, "rule-failure.json", result)
    return result


def test_capture_partial_positions(client, factory, ctx):
    payload, response = capture(
        client,
        ctx,
        [search_item("rank1"), {"jobName": "损坏的合成项"}, search_item("rank3")],
        key="partial",
    )
    assert (
        response["stored"] == response["partial"] == 1
        and response["parsed"] == response["failed"] == 0
    )
    assert response["jobsCreated"] == 2 and response["items"][0]["status"] == "partial"
    with factory() as session:
        observations = list(
            session.scalars(select(SearchObservation).order_by(SearchObservation.rank_abs))
        )
        ranks = [o.rank_abs for o in observations]
        positions = [o.pos_in_batch for o in observations]
        assert ranks == positions == [1, 3]
        errors = [
            json.loads(a.detail)
            for a in session.scalars(
                select(CaptureAnomaly).where(CaptureAnomaly.kind == "item_parse_failed")
            )
        ]
        assert (
            len(errors) == 1
            and errors[0]["position"] == 2
            and "encryptJobId" in errors[0]["reason"]
        )
        raw = session.scalar(select(RawResponse))
        run = session.scalar(select(SearchRun))
        batch = session.scalar(select(ResultBatch))
        assert (
            raw.parse_status == "partial"
            and run.status == "partial"
            and run.stop_reason == "rank_gaps"
        )
        assert batch.item_count == run.raw_item_count == 3 and run.unique_job_count == 2
        assert session.scalar(select(func.count()).select_from(Job)) == 2
        states = {
            "raw_status": raw.parse_status,
            "run_status": run.status,
            "stop_reason": run.stop_reason,
            "batch_item_count": batch.item_count,
            "unique_jobs": run.unique_job_count,
        }
    result = {
        "input": payload,
        "api": response,
        "valid_ranks": ranks,
        "valid_positions": positions,
        "errors": errors,
        **states,
    }
    save(ctx, "partial-capture.json", result)
    return result


def test_csv_formula_and_escaping(client, factory, ctx):
    titles = ["=1+1", "+SUM(1,2)", "-2+3", "@SUM(1,2)", '合成,含"引号"\n下一行']
    for index, title in enumerate(titles):
        post_job(client, job_input(ctx, f"csv{index}", title=title, company='合成,"工坊"\n二层'))
    data = get_dashboard(client, view="all")
    content, rows = csv_read(client, {"view": "all"})
    assert len(rows) == len(titles) == data["total"]
    by_id = {int(r["岗位ID"]): r for r in rows}
    for item in data["items"]:
        row = by_id[item["id"]]
        expected = "'" + item["title"] if item["title"][0] in "=+-@" else item["title"]
        assert row["职位"] == expected
        assert row["公司"] == item["company"] == '合成,"工坊"\n二层'
    decoded = content.decode("utf-8-sig")
    assert '""引号""' in decoded and '\n下一行"' in decoded
    (ctx["run_dir"] / "csv-edges.csv").write_bytes(content)
    result = {
        "bom_hex": content[:3].hex(),
        "formula_prefixes": ["=", "+", "-", "@"],
        "rows": rows,
        "parser": "csv.DictReader",
        "roundtrip_quotes_comma_newline": True,
        "separate_from_normal_database": str(ctx["database"]),
    }
    save(ctx, "csv-edges.json", result)
    return result
