"""Reproducible S2 suite. Supervisor launches only explicit isolated workers.

No app is imported by the supervisor. Each worker activates the unchanged S1
boundary before importing business code; one database is allowed per process.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
import tempfile
import traceback
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
SCENARIOS = ("normal", "filters", "rule_failure", "partial_capture", "csv_edges")
if not sys.flags.isolated:
    raise SystemExit("Required command: python -I scripts/offline_demo.py")


def dump(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def fresh_dir(parent, prefix):
    if parent.is_symlink():
        raise PermissionError("Symlink output roots are forbidden")
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=parent))


def worker(scenario, utc, parent):
    run_dir = fresh_dir(parent, scenario + "-")
    sys.path.insert(0, str(ROOT / "backend"))
    from app.offline_safety import activate

    database = activate(run_dir)
    tempfile.tempdir = str(run_dir)
    assert not database.exists()
    spec = importlib.util.spec_from_file_location(
        "s2_synthetic", ROOT / "tests/test_s2_synthetic.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    from app.main import app
    from fastapi.testclient import TestClient

    cases = []
    context = {"utc": datetime.fromisoformat(utc), "run_dir": run_dir, "database": database}
    with TestClient(app) as client:
        for name in module.SCENARIOS[scenario]:
            try:
                detail = getattr(module, name)(client, app.state.session_factory, context)
                cases.append({"case": name, "status": "PASS", "detail": detail})
            except Exception as error:  # noqa: BLE001 -- report failure, never fake a skip.
                traceback.print_exc()
                cases.append(
                    {"case": name, "status": "FAIL", "error": f"{type(error).__name__}: {error}"}
                )
    result = {
        "stage": "JW-S2-01",
        "scenario": scenario,
        "utc_baseline": utc,
        "database": str(database.relative_to(ROOT)),
        "fresh_before_app_import": True,
        "cases": cases,
        "pass": sum(c["status"] == "PASS" for c in cases),
        "fail": sum(c["status"] == "FAIL" for c in cases),
        "skip": 0,
    }
    (run_dir / "summary.json").write_text(dump(result))
    print(dump(result), end="")
    return int(result["fail"] > 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print the full summary JSON (including per-case details) to stdout",
    )
    parser.add_argument("--scenario", choices=SCENARIOS, help=argparse.SUPPRESS)
    parser.add_argument("--utc", help=argparse.SUPPRESS)
    parser.add_argument("--parent", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.scenario:
        if not args.utc or not args.parent:
            parser.error("workers require --utc and --parent")
        return worker(args.scenario, args.utc, args.parent)
    suite = fresh_dir(ROOT / ".offline-runs", "s2-suite-")
    utc = datetime.now(UTC).isoformat()
    commands = [("s1_regression", [sys.executable, "-I", "-B", "scripts/offline_check.py"])]
    commands += [
        (
            s,
            [
                sys.executable,
                "-I",
                "-B",
                "scripts/offline_demo.py",
                "--scenario",
                s,
                "--utc",
                utc,
                "--parent",
                str(suite),
            ],
        )
        for s in SCENARIOS
    ]
    receipts = []
    # Launches happen only here, outside all workers' deny-subprocess boundary.
    for name, command in commands:
        completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False)
        (suite / f"{name}.stdout.txt").write_text(completed.stdout)
        (suite / f"{name}.stderr.txt").write_text(completed.stderr)
        try:
            if name == "s1_regression":
                result = json.loads(completed.stdout)
            else:
                summaries = list(suite.glob(name + "-*/summary.json"))
                if len(summaries) != 1:
                    raise ValueError("Expected one worker summary")
                # Real application ERROR logs may share stdout. Keep those
                # bytes as evidence and read the worker's structured artifact.
                result = json.loads(summaries[0].read_text())
        except ValueError:
            result = {"pass": 0, "fail": 1, "skip": 0, "error": "worker produced no JSON summary"}
        receipt = {
            "scenario": name,
            "command": command,
            "cwd": str(ROOT),
            "exit_code": completed.returncode,
            "summary": result,
        }
        (suite / f"{name}.receipt.json").write_text(dump(receipt))
        receipts.append(receipt)
        print(
            f"{name}: exit={completed.returncode}, {result['pass']} PASS / {result['fail']} FAIL / {result['skip']} SKIP",
            flush=True,
        )
    result = {
        "task": "JW-S2-01",
        "utc_baseline": utc,
        "run_directory": str(suite.relative_to(ROOT)),
        "python": sys.version.split()[0],
        "packages": {n: version(n) for n in ("fastapi", "pydantic", "sqlalchemy", "httpx")},
        "runs": receipts,
        "pass": sum(r["summary"]["pass"] for r in receipts),
        "fail": sum(r["summary"]["fail"] for r in receipts),
        "skip": sum(r["summary"]["skip"] for r in receipts),
    }
    summary_path = suite / "summary.json"
    summary_path.write_text(dump(result))
    if args.verbose:
        print(dump(result), end="")
    else:
        compact = {
            "task": result["task"],
            "utc_baseline": result["utc_baseline"],
            "run_directory": result["run_directory"],
            "detail_summary_path": str(summary_path.relative_to(ROOT)),
            "python": result["python"],
            "packages": result["packages"],
            "runs": [
                {
                    "scenario": r["scenario"],
                    "exit_code": r["exit_code"],
                    "pass": r["summary"]["pass"],
                    "fail": r["summary"]["fail"],
                    "skip": r["summary"]["skip"],
                }
                for r in receipts
            ],
            "pass": result["pass"],
            "fail": result["fail"],
            "skip": result["skip"],
        }
        print(dump(compact), end="")
    return int(any(r["exit_code"] != 0 or r["summary"]["fail"] for r in receipts))


if __name__ == "__main__":
    raise SystemExit(main())
