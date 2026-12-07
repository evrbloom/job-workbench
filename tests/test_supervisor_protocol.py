"""Pure receipt-validator examples; these are not API/business cases."""

from __future__ import annotations

import pytest

EXAMPLES = (
    "pass",
    "nonzero_with_pass",
    "failed_case",
    "worker_error",
    "missing_summary",
    "count_mismatch",
    "case_mismatch",
    "skip_not_success",
    "unknown_status",
)


@pytest.mark.parametrize("example", EXAMPLES)
def test_receipt_protocol(supervisor_module, example):
    summary = {"cases": [{"case": "probe", "status": "PASS"}], "pass": 1, "fail": 0, "skip": 0}
    exit_code = 0
    expected_error = supervisor_module.WorkerHarnessError
    if example == "pass":
        assert supervisor_module.validate_result(0, summary, ("probe",)) == {
            "pass": 1,
            "fail": 0,
            "error": 0,
            "skip": 0,
        }
        return
    if example == "nonzero_with_pass":
        exit_code = 2
    elif example == "failed_case":
        exit_code = 1
        summary.update(cases=[{"case": "probe", "status": "FAIL"}], **{"pass": 0, "fail": 1})
        expected_error = supervisor_module.WorkerCaseFailure
    elif example == "worker_error":
        exit_code = 2
        summary.update(cases=[{"case": "probe", "status": "ERROR"}], **{"pass": 0, "error": 1})
    elif example == "missing_summary":
        summary = None
    elif example == "count_mismatch":
        summary["pass"] = 0
    elif example == "case_mismatch":
        summary["cases"][0]["case"] = "unexpected"
    elif example == "skip_not_success":
        summary.update(cases=[{"case": "probe", "status": "SKIP"}], **{"pass": 0, "skip": 1})
    elif example == "unknown_status":
        summary["cases"][0]["status"] = "UNKNOWN"
    with pytest.raises(expected_error):
        supervisor_module.validate_result(exit_code, summary, ("probe",))
