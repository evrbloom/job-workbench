"""Pytest items supervise isolated real API workers, without importing app here."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TREE = ast.parse((ROOT / "tests/worker_n1_cases.py").read_text())
NEW_CASES = next(
    ast.literal_eval(n.value)
    for n in TREE.body
    if isinstance(n, ast.Assign)
    and any(isinstance(t, ast.Name) and t.id == "CASE_NAMES" for t in n.targets)
)


@pytest.mark.parametrize(
    "scenario",
    ("s1_regression", "normal", "filters", "rule_failure", "partial_capture", "csv_edges"),
)
def test_legacy(worker_supervisor, scenario):
    receipt = worker_supervisor.run(scenario)
    assert receipt["validation"] == "PASS" and receipt["exit_code"] == 0


@pytest.mark.parametrize("scenario", NEW_CASES)
def test_new_business(worker_supervisor, scenario):
    receipt = worker_supervisor.run(scenario)
    assert receipt["validation"] == "PASS" and receipt["exit_code"] == 0
