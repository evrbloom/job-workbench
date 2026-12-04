"""Independent offline Flow suite; each case gets the original boundary and a new DB."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import traceback
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLOW_CASES = tuple(f"F{i:02d}" for i in range(1, 9))
ASSEMBLY_CASES = tuple(f"A{i:02d}" for i in range(1, 22))
PROPOSAL_CASES = ("P01",)
SCOPE_CASES = ("S01", "S02")
CASES = (*FLOW_CASES, *ASSEMBLY_CASES, *PROPOSAL_CASES, *SCOPE_CASES)
sys.dont_write_bytecode = True


def dump(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def worker(case, parent):
    runs = ROOT / ".offline-runs"
    if runs.is_symlink() or not parent.resolve().is_relative_to(runs.resolve()):
        raise PermissionError("Worker output must be inside this project's run root")
    for ancestor in (parent, *parent.parents):
        if ancestor.is_symlink():
            raise PermissionError("Symlink worker parents are forbidden")
        if ancestor == ROOT:
            break
    folder = Path(tempfile.mkdtemp(prefix=case + "-", dir=parent))
    order, reads = [], []
    phase = ["bootstrap"]
    context = {"requests": [], "utc_baseline": datetime.now(UTC).isoformat()}
    status, error = "PASS", None
    try:
        sys.path.insert(0, str(ROOT / "backend"))
        if case == "A01":
            import app.config_bundle as cfg
            from app.config_bundle import bind_offline_flow_bundle

            try:
                bind_offline_flow_bundle()
            except RuntimeError as rejected:
                context["rejection"] = {"type": type(rejected).__name__, "message": str(rejected)}
            else:
                raise AssertionError("Binding without isolation succeeded")
            assert cfg._offline_flow_bundle is None and "app.main" not in sys.modules
            assert not (folder / "synthetic.sqlite3").exists()
            order.append("unisolated_binding_rejected")
        else:
            # Deliberately inherit hostile configuration to verify the original cleanup.
            os.environ["JOB_HUNTER_CONFIG_DIR"] = str(ROOT)
            os.environ["DATABASE_URL"] = "sqlite:///forbidden.sqlite3"
            from app.offline_safety import activate

            database = activate(folder)
            assert "JOB_HUNTER_CONFIG_DIR" not in os.environ and "DATABASE_URL" not in os.environ
            order.append("activate")
            tempfile.tempdir = str(folder)

            def observe_read(event, args):
                if event == "open" and isinstance(args[0], (str, bytes)):
                    path = Path(os.fsdecode(args[0]))
                    if path.suffix == ".toml" or path.name in {"README.md", "decisions.md"}:
                        reads.append({"phase": phase[0], "path": str(path.resolve())})

            sys.addaudithook(observe_read)  # Observation only; original hook remains authoritative.
            sys.path.insert(0, str(ROOT / "scripts"))
            import app.config_bundle as cfg
            from flow_demo_config import configuration_receipt, write_demo_config

            phase[0] = "generation"
            if case != "F08":
                write_demo_config()
            spec = importlib.util.spec_from_file_location(
                "flow_worker_cases", ROOT / "tests/worker_flow_cases.py"
            )
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            order.append("guarded_worker_module")
            if case in ASSEMBLY_CASES:
                phase[0] = "assembly_rejection"
                context.update(module.assembly(case, cfg, folder, write_demo_config))
            else:
                phase[0] = "binding"
                bundle = cfg.config_bundle() if case == "F08" else cfg.bind_offline_flow_bundle()
                order.append("default_bundle" if case == "F08" else "bind_bundle")
                assert not database.exists()
                context["database_absent_after_binding"] = True
                phase[0] = "evidence"
                config = configuration_receipt(bundle)
                (folder / "configuration.json").write_text(dump(config))
                if case != "F08":
                    assert sum(map(len, config["differences"].values())) == 5
                else:
                    assert config["differences"] == {}
                phase[0] = "consumers"
                consumers = module.consumer_receipt(bundle, overlay=case != "F08")
                (folder / "consumers.json").write_text(dump(consumers))
                context["consumers"] = consumers
                assert not [r for r in reads if r["phase"] == "consumers"]
                order.append("preflight_consumers")
                if case == "P01":
                    context["proposal_assertion"] = (
                        "legacy vocabulary retains nonautomatic terms; daily executes only P0"
                    )
                    assert consumers["legacy_projection"] == [
                        {
                            "source": "boss",
                            "term": "软件工程师",
                            "priority": "p0",
                            "automated": True,
                        },
                        {"source": "boss", "term": "数据库", "priority": "p2", "automated": False},
                        {
                            "source": "boss",
                            "term": "技术文档",
                            "priority": "spare",
                            "automated": False,
                        },
                    ]
                    assert len(consumers["daily_roots"]) == 1
                    root = consumers["daily_roots"][0]
                    assert root["identity"]["query"] == "软件工程师"
                    assert {r["priority"] for r in root["directionRequirements"]} == {"p0"}
                else:
                    phase[0] = "application"
                    from app.main import app
                    from fastapi.testclient import TestClient

                    order.append("app.main")
                    with TestClient(app) as client:
                        context["initial_facts"] = module.snapshot(app.state.session_factory)
                        assert all(
                            not rows
                            for name, rows in context["initial_facts"].items()
                            if name != "RiskEvent"
                        )
                        seeds = context["initial_facts"]["RiskEvent"]
                        assert len(seeds) == 3 and all(r["origin"] == "imported" for r in seeds)
                        assert all(
                            datetime.fromisoformat(r["occurred_at"]).replace(tzinfo=UTC)
                            < datetime.now(UTC)
                            for r in seeds
                        )
                        if case in SCOPE_CASES:
                            module.run_scope_regression(
                                app.state.session_factory, context, client, case
                            )
                        else:
                            module.run_flow(case, client, app.state.session_factory, context)
                    assert not [r for r in reads if r["phase"] == "application"]
                    context["app_module_sources"] = {
                        name: str(Path(mod.__file__).resolve())
                        for name, mod in sorted(sys.modules.items())
                        if (name == "app" or name.startswith("app."))
                        and getattr(mod, "__file__", None)
                    }
                    assert all(
                        Path(p).is_relative_to(ROOT / "backend/app")
                        for p in context["app_module_sources"].values()
                    )
                phase[0] = "evidence"
                assert configuration_receipt(bundle) == config
    except AssertionError as failure:
        status, error = "FAIL", str(failure)
        traceback.print_exc()
    except Exception as failure:  # noqa: BLE001 -- preserve actual worker errors.
        status, error = "ERROR", f"{type(failure).__name__}: {failure}"
        traceback.print_exc()
    context["app_module_sources"] = {
        name: str(Path(mod.__file__).resolve())
        for name, mod in sorted(sys.modules.items())
        if (name == "app" or name.startswith("app.")) and getattr(mod, "__file__", None)
    }
    result = {
        "task": "JW-S3-01B",
        "scenario": case,
        "utc_baseline": context["utc_baseline"],
        "run_directory": str(folder.relative_to(ROOT)),
        "bootstrap_order": order,
        "cases": [{"case": case, "status": status, "error": error, "detail": context}],
        "pass": int(status == "PASS"),
        "fail": int(status == "FAIL"),
        "error": int(status == "ERROR"),
        "skip": 0,
    }
    (folder / "file-reads.json").write_text(dump(reads))
    (folder / "summary.json").write_text(dump(result))
    print(
        dump(
            {k: result[k] for k in ("scenario", "run_directory", "pass", "fail", "error", "skip")}
        ),
        end="",
    )
    return 2 if result["error"] else result["fail"]


def validate(exit_code, summary, case):
    if not isinstance(summary, dict) or summary.get("scenario") != case:
        raise ValueError("Missing/wrong worker summary")
    rows = summary.get("cases")
    if not isinstance(rows, list) or len(rows) != 1 or rows[0].get("case") != case:
        raise ValueError("Wrong worker case set")
    actual = rows[0].get("status")
    if actual not in {"PASS", "FAIL", "ERROR"}:
        raise ValueError("Unknown or skipped worker status")
    counts = {
        key: int(actual == state)
        for key, state in (("pass", "PASS"), ("fail", "FAIL"), ("error", "ERROR"))
    }
    counts["skip"] = 0
    if any(type(summary.get(k)) is not int or summary[k] != v for k, v in counts.items()):
        raise ValueError("Worker summary count mismatch")
    if exit_code != (0 if actual == "PASS" else 1 if actual == "FAIL" else 2):
        raise ValueError("Exit code contradicts worker summary")
    return counts


def main():
    if not sys.flags.isolated:
        raise RuntimeError("Use python -I -B scripts/offline_flow_demo.py")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=CASES, help="Run one explicitly named case")
    parser.add_argument("--worker-case", choices=CASES, help=argparse.SUPPRESS)
    parser.add_argument("--parent", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker_case:
        if args.parent is None or args.case:
            parser.error("Worker requires one parent and no supervisor case")
        return worker(args.worker_case, args.parent)
    if args.parent is not None:
        parser.error("No external output/configuration directory is accepted")
    runs = ROOT / ".offline-runs"
    if runs.is_symlink():
        raise PermissionError("Symlink run root is forbidden")
    runs.mkdir(mode=0o700, exist_ok=True)
    suite = Path(tempfile.mkdtemp(prefix="flow-suite-", dir=runs))
    receipts = []
    for case in (args.case,) if args.case else CASES:
        parent = suite / case
        parent.mkdir(mode=0o700)
        command = [
            sys.executable,
            "-I",
            "-B",
            str(Path(__file__).resolve()),
            "--worker-case",
            case,
            "--parent",
            str(parent),
        ]
        result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False)
        (parent / "stdout.txt").write_text(result.stdout)
        (parent / "stderr.txt").write_text(result.stderr)
        receipt = {
            "case": case,
            "command": command,
            "cwd": str(ROOT),
            "exit_code": result.returncode,
        }
        try:
            paths = list(parent.glob("*/summary.json"))
            if len(paths) != 1:
                raise ValueError("Expected exactly one fresh worker summary")
            summary = json.loads(paths[0].read_text())
            receipt["summary"] = summary
            receipt["counts"] = validate(result.returncode, summary, case)
            receipt["validated"] = True
        except Exception as failure:  # noqa: BLE001 -- invalid transport must never pass.
            receipt.update(validated=False, validation_error=f"{type(failure).__name__}: {failure}")
        (parent / "receipt.json").write_text(dump(receipt))
        receipts.append(receipt)
        print(
            f"{case}: exit={result.returncode}, validated={receipt['validated']}, counts={receipt.get('counts')}",
            flush=True,
        )
    totals = {
        k: sum(r.get("counts", {}).get(k, 0) for r in receipts)
        for k in ("pass", "fail", "error", "skip")
    }
    summary = {
        "task": "JW-S3-01B",
        "run_directory": str(suite.relative_to(ROOT)),
        "counts": totals,
        "invalid_receipts": sum(not r["validated"] for r in receipts),
        "groups": {
            name: {
                k: sum(r.get("counts", {}).get(k, 0) for r in receipts if r["case"] in cases)
                for k in totals
            }
            for name, cases in (
                ("flow", FLOW_CASES),
                ("assembly", ASSEMBLY_CASES),
                ("proposal_probe", PROPOSAL_CASES),
                ("scope_regression", SCOPE_CASES),
            )
        },
    }
    (suite / "summary.json").write_text(dump(summary))
    print(dump(summary), end="")
    return int(summary["invalid_receipts"] > 0 or totals["fail"] > 0 or totals["error"] > 0)


if __name__ == "__main__":
    raise SystemExit(main())
