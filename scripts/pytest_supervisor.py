"""No-app pytest supervision, strict child receipt validation and separate metrics."""

from __future__ import annotations

import ast
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LEGACY_SCENARIOS = (
    "s1_regression",
    "normal",
    "filters",
    "rule_failure",
    "partial_capture",
    "csv_edges",
)


class WorkerHarnessError(RuntimeError):
    """Startup, transport, summary or exit/summary disagreement."""


class WorkerCaseFailure(AssertionError):
    """A real case assertion failed, with a matching nonzero child exit."""


def literal(name: str, path: Path):
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            return ast.literal_eval(node.value)
    raise WorkerHarnessError(f"Missing explicit case declaration: {name}")


def c_cases() -> tuple[str, ...]:
    return literal("CASE_NAMES", ROOT / "tests/worker_n1_cases.py")


def expected_cases(scenario: str) -> tuple[str, ...]:
    if scenario == "s1_regression":
        return literal("TEST_CASES", ROOT / "tests/test_s1_synthetic.py")
    if scenario in LEGACY_SCENARIOS:
        return literal("SCENARIOS", ROOT / "tests/test_s2_synthetic.py")[scenario]
    if scenario in c_cases():
        return (scenario,)
    raise WorkerHarnessError(f"Unknown scenario: {scenario}")


def validate_result(exit_code: int, summary, expected: tuple[str, ...]) -> dict:
    if not isinstance(summary, dict) or not expected:
        raise WorkerHarnessError("Missing structured summary or expected cases")
    cases = summary.get("cases")
    if not isinstance(cases, list) or any(not isinstance(case, dict) for case in cases):
        raise WorkerHarnessError("Invalid case array")
    if [case.get("case") for case in cases] != list(expected):
        raise WorkerHarnessError("Missing, duplicate, reordered or unexpected cases")
    statuses = [case.get("status") for case in cases]
    if any(status not in {"PASS", "FAIL", "ERROR"} for status in statuses):
        raise WorkerHarnessError("Unsupported/skipped status cannot prove selected cases passed")
    actual = {
        "pass": statuses.count("PASS"),
        "fail": statuses.count("FAIL"),
        "error": statuses.count("ERROR"),
        "skip": 0,
    }
    for key, count in actual.items():
        observed = summary.get(key, 0) if key == "error" else summary.get(key)
        if type(observed) is not int or observed != count:
            raise WorkerHarnessError(f"Inconsistent {key} counter")
    if actual["error"] or summary.get("bootstrap_error"):
        raise WorkerHarnessError("Worker reported an execution error")
    if actual["fail"]:
        if exit_code == 0:
            raise WorkerHarnessError("Failed cases disagree with zero exit status")
        raise WorkerCaseFailure("Worker case assertion failed; see raw receipt")
    if exit_code != 0 or actual["pass"] != len(expected):
        raise WorkerHarnessError("Child exit status or selected-case completion is not successful")
    return actual


def json_tail(stdout: str) -> dict:
    starts = list(re.finditer(r"^\{\n", stdout, re.MULTILINE))
    if not starts:
        raise WorkerHarnessError("Child produced no structured JSON document")
    return json.loads(stdout[starts[-1].start() :])


class WorkerSupervisor:
    def __init__(self, directory: Path, executable: str, utc: str):
        self.directory = directory
        self.executable = executable
        self.utc = utc
        self.receipts = []

    def run(self, scenario: str) -> dict:
        folder = self.directory / scenario
        folder.mkdir(mode=0o700)
        if scenario == "s1_regression":
            command = [self.executable, "-I", "-B", "scripts/offline_check.py"]
        elif scenario in LEGACY_SCENARIOS:
            command = [
                self.executable,
                "-I",
                "-B",
                "scripts/offline_demo.py",
                "--scenario",
                scenario,
                "--utc",
                self.utc,
                "--parent",
                str(folder),
            ]
        else:
            command = [
                self.executable,
                "-I",
                "-B",
                "scripts/offline_worker_n1.py",
                "--case",
                scenario,
                "--utc",
                self.utc,
                "--parent",
                str(folder),
            ]
        receipt = {
            "scenario": scenario,
            "command": command,
            "cwd": str(ROOT),
            "kind": "legacy" if scenario in LEGACY_SCENARIOS else "new_business",
            "exit_code": None,
        }
        (folder / "stdout.txt").write_text("")
        (folder / "stderr.txt").write_text("")
        try:
            completed = subprocess.run(
                command, cwd=ROOT, capture_output=True, text=True, check=False, timeout=180
            )
            receipt["exit_code"] = completed.returncode
            (folder / "stdout.txt").write_text(completed.stdout)
            (folder / "stderr.txt").write_text(completed.stderr)
            if scenario == "s1_regression":
                stdout_summary = json_tail(completed.stdout)
                run_dir = (ROOT / stdout_summary["run_directory"]).resolve()
                if not run_dir.is_relative_to(ROOT / ".offline-runs") or run_dir.is_symlink():
                    raise WorkerHarnessError("S1 summary path outside run output")
                summary = json.loads((run_dir / "summary.json").read_text())
                if summary != stdout_summary:
                    raise WorkerHarnessError("S1 stdout and saved summary disagree")
                receipt["summary_path"] = str((run_dir / "summary.json").relative_to(ROOT))
            else:
                paths = list(folder.glob("*/summary.json"))
                if len(paths) != 1:
                    raise WorkerHarnessError("Expected exactly one new worker summary")
                summary = json.loads(paths[0].read_text())
                receipt["summary_path"] = str(paths[0].relative_to(ROOT))
            receipt["summary"] = summary
            receipt["case_counts"] = validate_result(
                completed.returncode, summary, expected_cases(scenario)
            )
            receipt["validation"] = "PASS"
            return receipt
        except WorkerCaseFailure as error:
            receipt.update(validation="FAIL", validation_error=str(error))
            raise
        except Exception as error:  # Retain and expose every harness failure.
            if isinstance(error, subprocess.TimeoutExpired):
                for name, value in (("stdout", error.stdout), ("stderr", error.stderr)):
                    output = value.decode(errors="replace") if isinstance(value, bytes) else value
                    (folder / f"{name}.txt").write_text(output or "")
                receipt["exit_code_unavailable_reason"] = (
                    "subprocess timeout; no observed returncode"
                )
            receipt.update(validation="ERROR", validation_error=f"{type(error).__name__}: {error}")
            if isinstance(error, WorkerHarnessError):
                raise
            raise WorkerHarnessError(f"Worker transport/summary error: {error}") from error
        finally:
            self.receipts.append(receipt)
            (folder / "receipt.json").write_text(
                json.dumps(receipt, ensure_ascii=False, indent=2) + "\n"
            )

    def metrics(self) -> dict:
        valid = [r for r in self.receipts if r.get("validation") == "PASS"]
        counts = {}
        for kind in ("legacy", "new_business"):
            group = [r for r in valid if r["kind"] == kind]
            counts[kind] = {
                key: sum(r["case_counts"][key] for r in group)
                for key in ("pass", "fail", "error", "skip")
            }
        matrix = [
            case["detail"]["matrix"]
            for r in valid
            if r["scenario"] == "filters"
            for case in r["summary"]["cases"]
        ]
        return {
            "validated_workers": len(valid),
            "worker_receipts": len(self.receipts),
            "case_counts": counts,
            "legacy_filter_matrix_rows": sum(map(len, matrix)),
            "failed_or_error_workers": sum(r.get("validation") != "PASS" for r in self.receipts),
        }
