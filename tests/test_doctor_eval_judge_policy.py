"""Doctor reports unavailable required eval judges without making model calls."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-doctor-eval-judge-")

import contextlib
import io
from unittest.mock import patch

from spendguard.manage.admission import gate
from spendguard.manage.admission import bulkgate
from spendguard import lane_balance


def test_doctor_eval_judge_refusal():
    output = io.StringIO()
    refusal = bulkgate.SpendGateRefused("candidate: quality unavailable; set gate.eval_judge_quality_bar")
    with patch.object(bulkgate, "require_eval", return_value=True), \
         patch.object(lane_balance, "resolve_lane_gate_judge", side_effect=refusal), \
         contextlib.redirect_stdout(output):
        gate._report_doctor_eval_judge_policy()
    assert "require_eval on, no admissible eval judge" in output.getvalue()
    assert "candidate: quality unavailable" in output.getvalue()


def test_doctor_eval_judge_not_required():
    with patch.object(bulkgate, "require_eval", return_value=False), \
         patch.object(lane_balance, "resolve_lane_gate_judge") as resolve:
        gate._report_doctor_eval_judge_policy()
    resolve.assert_not_called()


if __name__ == "__main__":
    test_doctor_eval_judge_refusal()
    test_doctor_eval_judge_not_required()
