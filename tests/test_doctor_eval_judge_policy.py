"""Doctor reports recorded eval judge lane state without probing."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-doctor-eval-judge-")

import contextlib
import io
from unittest.mock import patch

from spendguard.manage.admission import gate, bulkgate
from spendguard import lane_balance

JUDGE = "fixture-judge"
READY_LANE = "ready-lane"
READY_MODEL = "ready-model"


def _doctor_recorded_output(state, timestamp):
    output = io.StringIO()
    with (patch.object(bulkgate, "require_eval", return_value=True),
          patch.object(lane_balance, "resolve_lane_gate_judge", return_value=(JUDGE, "pinned")),
          patch.object(lane_balance, "recorded_lane_gate_judge_state", return_value=("judge-lane", state, timestamp, [(READY_LANE, [READY_MODEL])]), create=True),
          patch.object(lane_balance, "_preflight_lane_gate_judge", side_effect=AssertionError("writes")),
          contextlib.redirect_stdout(output)):
        gate._report_doctor_eval_judge_policy()
    return output.getvalue()


def test_doctor_eval_judge_not_required():
    with patch.object(bulkgate, "require_eval", return_value=False), \
         patch.object(lane_balance, "resolve_lane_gate_judge") as resolve:
        gate._report_doctor_eval_judge_policy()
    resolve.assert_not_called()


def test_doctor_pinned_judge_lane_not_ready():
    output = _doctor_recorded_output(False, "2026-12-01T00:00:00+00:00")
    assert "🔴" in output and JUDGE in output and READY_LANE in output and READY_MODEL in output
    assert "--eval-model" in output and "gate.eval_model" in output and "ago" in output


def test_doctor_pinned_judge_lane_ready():
    output = _doctor_recorded_output(True, "2026-12-01T00:00:00+00:00")
    assert "🔴" not in output and JUDGE in output and "READY" in output and "ago" in output


def test_doctor_judge_lane_no_record():
    output = _doctor_recorded_output(None, "")
    assert "🔴" in output and "not checked: no recorded state" in output


def test_recorded_judge_state_uses_cache_and_health():
    from spendguard import reliability
    from spendguard.platform import platform_accessors
    rows = [{"kind": "lane", "resource": "bad-lane", "ts": "2026-12-01T00:00:00+00:00"},
            {"kind": "metered", "resource": READY_LANE, "ts": "2026-12-01T00:00:00+00:00"}]
    observations = {"bad-lane": (True, "2026-11-01T00:00:00+00:00"), READY_LANE: (True, "2026-12-01T00:00:00+00:00")}
    with (patch.object(reliability, "health_reds", return_value=rows) as health,
          patch.object(platform_accessors, "resolve__last_probe_ok", side_effect=lambda lane, **kw: observations[lane]),
          patch.object(lane_balance._reference_data_accessors, "resolve_lanes", return_value=list(observations)),
          patch.object(lane_balance._reference_data_accessors, "resolve_lane_provider", side_effect=lambda lane: lane),
          patch.object(lane_balance._reference_data_accessors, "resolve_lane_model_ids", return_value=[READY_MODEL]),
          patch.object(lane_balance._reference_data_accessors, "resolve_configured_base", return_value=READY_MODEL),
          patch.object(lane_balance._execution_accessors, "resolve_provider_for", return_value="bad-lane")):
        lane, state, timestamp, candidates = lane_balance.recorded_lane_gate_judge_state(JUDGE)
    assert (lane, state, timestamp) == ("bad-lane", False, rows[0]["ts"])
    assert candidates == [(READY_LANE, [READY_MODEL])]
    health.assert_called_once_with(read_only=True)


if __name__ == "__main__":
    test_doctor_eval_judge_not_required()
    test_doctor_pinned_judge_lane_not_ready()
    test_doctor_pinned_judge_lane_ready()
    test_doctor_judge_lane_no_record()
    test_recorded_judge_state_uses_cache_and_health()
