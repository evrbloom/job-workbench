"""Run only explicitly listed synthetic cases, with no sockets or listeners."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import traceback
from importlib.metadata import version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
# -I is required to remove inherited PYTHONPATH and user site packages before
# any project import. Third-party packages come from the chosen interpreter.
if not sys.flags.isolated:
    raise SystemExit("Required command: python -I scripts/offline_check.py")
sys.path.insert(0, str(ROOT / "backend"))

from app.offline_safety import activate


def main() -> int:
    runs = ROOT / ".offline-runs"
    if runs.is_symlink():
        raise PermissionError("Symlink output roots are forbidden")
    runs.mkdir(mode=0o700, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="s1-", dir=runs))
    inherited = sorted(k for k in os.environ if k.startswith("JOB_HUNTER_") or k == "DATABASE_URL")
    database = activate(run_dir)
    import tempfile as isolated_tempfile

    isolated_tempfile.tempdir = str(run_dir)
    spec = importlib.util.spec_from_file_location(
        "s1_synthetic", ROOT / "tests/test_s1_synthetic.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    results = []
    for name in module.TEST_CASES:
        try:
            detail = getattr(module, name)(run_dir, database)
            results.append({"case": name, "status": "PASS", "detail": detail})
        except Exception as error:  # noqa: BLE001 -- preserve every failed case and exit nonzero.
            results.append(
                {"case": name, "status": "FAIL", "error": f"{type(error).__name__}: {error}"}
            )
            traceback.print_exc()
    summary = {
        "stage": "S1阶段稿",
        "run_directory": str(run_dir.relative_to(ROOT)),
        "python": sys.version.split()[0],
        "packages": {
            name: version(name) for name in ("fastapi", "pydantic", "sqlalchemy", "httpx")
        },
        "fresh_database": str(database.relative_to(ROOT)),
        "sanitized_inherited_keys": inherited,
        "cases": results,
        "pass": sum(r["status"] == "PASS" for r in results),
        "fail": sum(r["status"] == "FAIL" for r in results),
        "skip": 0,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    return 1 if summary["fail"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
