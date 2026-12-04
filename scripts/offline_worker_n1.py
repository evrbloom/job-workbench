"""Execute one C case in one fresh process/database with the existing boundary."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import tempfile
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True


def main() -> int:
    if not sys.flags.isolated:
        raise RuntimeError("Worker requires -I")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", required=True)
    parser.add_argument("--utc", required=True)
    parser.add_argument("--parent", type=Path, required=True)
    args = parser.parse_args()
    runs = ROOT / ".offline-runs"
    parent = args.parent.resolve()
    if runs.is_symlink() or not parent.is_relative_to(runs.resolve()) or args.parent.is_symlink():
        raise PermissionError("Worker parent must be inside this project's .offline-runs")
    run_dir = Path(tempfile.mkdtemp(prefix="case-", dir=parent))
    cases = []
    error_count = 0
    bootstrap_order = []
    try:
        assert "app.main" not in sys.modules
        sys.path.insert(0, str(ROOT / "backend"))
        from app.offline_safety import activate

        database = activate(run_dir)
        bootstrap_order.append("activate")
        tempfile.tempdir = str(run_dir)
        assert not database.exists()
        spec = importlib.util.spec_from_file_location(
            "n1_worker_cases", ROOT / "tests/worker_n1_cases.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        bootstrap_order.append("guarded_worker_module")
        if args.case not in module.CASE_NAMES:
            raise ValueError("Unknown explicit C case")
        from app.main import app
        from fastapi.testclient import TestClient

        bootstrap_order.append("app.main")
        with TestClient(app) as client:
            assert all(
                count == 0
                for count in module.counts(module.state(app.state.session_factory)).values()
            )
            try:
                detail = getattr(module, args.case)(
                    client,
                    app.state.session_factory,
                    {"utc": datetime.fromisoformat(args.utc), "run_dir": run_dir},
                )
                cases.append({"case": args.case, "status": "PASS", "detail": detail})
            except AssertionError as error:
                traceback.print_exc()
                cases.append({"case": args.case, "status": "FAIL", "error": str(error)})
            except Exception as error:  # noqa: BLE001 -- preserve actual worker errors.
                traceback.print_exc()
                cases.append(
                    {
                        "case": args.case,
                        "status": "ERROR",
                        "error": f"{type(error).__name__}: {error}",
                    }
                )
                error_count = 1
    except Exception as error:  # noqa: BLE001 -- bootstrap failure is never a success.
        traceback.print_exc()
        error_count = 1
        bootstrap_error = f"{type(error).__name__}: {error}"
    else:
        bootstrap_error = None
    result = {
        "task": "JW-N1-01C",
        "scenario": args.case,
        "utc_baseline": args.utc,
        "database": str((run_dir / "synthetic.sqlite3").relative_to(ROOT)),
        "cases": cases,
        "pass": sum(c["status"] == "PASS" for c in cases),
        "fail": sum(c["status"] == "FAIL" for c in cases),
        "error": error_count,
        "skip": 0,
        "bootstrap_error": bootstrap_error,
        "bootstrap_order": bootstrap_order,
    }
    output = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    (run_dir / "summary.json").write_text(output)
    print(output, end="")
    return 2 if error_count else int(result["fail"] > 0)


if __name__ == "__main__":
    raise SystemExit(main())
