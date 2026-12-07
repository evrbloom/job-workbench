"""Canonical pytest supervision for root and backend; never import business app."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent
# Worker modules keep their own import guards and are never pytest test modules.
collect_ignore = [
    "tests/test_s1_synthetic.py",
    "tests/test_s2_synthetic.py",
    "tests/worker_n1_cases.py",
]


def pytest_configure(config):
    if not config.getoption("file_or_dir") and config.invocation_params.dir.resolve() in {
        ROOT,
        ROOT / "backend",
    }:
        # pytest 8 ignores testpaths when invocation_dir differs from rootdir.
        config.args = [str(ROOT / "tests")]
    runs = ROOT / ".offline-runs"
    if runs.is_symlink():
        raise pytest.UsageError("Symlink run root is forbidden")
    runs.mkdir(mode=0o700, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="pytest-c-", dir=runs))
    spec = importlib.util.spec_from_file_location(
        "jw_supervisor", ROOT / "scripts/pytest_supervisor.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    config._jw_module = module
    config._jw_supervisor = module.WorkerSupervisor(
        directory, sys.executable, datetime.now(UTC).isoformat()
    )


@pytest.fixture(scope="session")
def supervisor_module(request):
    return request.config._jw_module


@pytest.fixture(scope="session")
def worker_supervisor(request):
    return request.config._jw_supervisor


def pytest_collection_finish(session):
    data = {
        "rootdir": str(session.config.rootpath),
        "configfile": str(session.config.inipath),
        "invocation_dir": str(session.config.invocation_params.dir),
        "nodeids": [item.nodeid for item in session.items],
        "items": len(session.items),
    }
    (session.config._jw_supervisor.directory / "collection.json").write_text(
        json.dumps(data, indent=2) + "\n"
    )


def pytest_sessionfinish(session, exitstatus):
    terminal = session.config.pluginmanager.get_plugin("terminalreporter")
    stats = terminal.stats if terminal else {}
    framework = {
        name: len(stats.get(name, []))
        for name in ("passed", "failed", "error", "skipped", "xfailed", "xpassed", "deselected")
    }
    parent_app = sorted(name for name in sys.modules if name == "app" or name.startswith("app."))
    if parent_app:
        session.exitstatus = 3
    data = {
        "pytest_exit_code": int(session.exitstatus),
        "hook_exitstatus": int(exitstatus),
        "collected_items": session.testscollected,
        "collect_only": session.config.option.collectonly,
        "framework": framework,
        "parent_app_modules": parent_app,
        "workers": session.config._jw_supervisor.metrics(),
        "evidence_directory": str(session.config._jw_supervisor.directory.relative_to(ROOT)),
    }
    (session.config._jw_supervisor.directory / "pytest-summary.json").write_text(
        json.dumps(data, indent=2) + "\n"
    )


def pytest_terminal_summary(terminalreporter):
    directory = terminalreporter.config._jw_supervisor.directory
    terminalreporter.write_line(f"JW-N1-01C evidence: {directory.relative_to(ROOT)}")
