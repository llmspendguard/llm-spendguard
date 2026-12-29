"""Lane outcomes update the lane window instead of the metered provider window."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-window-outcomes-")
from unittest.mock import patch

from spendguard import dispatch
from spendguard.generate.execution import adapters

LANE_NAME = "zai-coding"
MODEL_NAME = "zai:glm-5.3"
VENDOR_NAME = "zai"
WINDOW_KEY = f"lane:{LANE_NAME}"
RATE_LIMIT_STATUS = 429
STANDIN_CALLS = 4


def test_guarded_lane_window_outcomes():
    failure = {"executor": LANE_NAME, "error": "rate limited", "status_code": RATE_LIMIT_STATUS}
    success = {"executor": LANE_NAME, "error": None, "text": "ok", "out_tok": 1,
               "finish_reason": "stop"}
    with patch.object(adapters, "provider_for", return_value=VENDOR_NAME), \
         patch.object(adapters, "_input_fits", return_value=(True, "")), \
         patch.object(adapters, "output_budget", return_value=100), \
         patch.object(adapters, "call", side_effect=[failure, success]), \
         patch.object(dispatch, "record_shared_concurrency_outcome") as outcome, \
         patch.object(dispatch, "grow_connection_window") as grow:
        adapters._call_guarded(MODEL_NAME, "prompt", _no_sub=True)
        outcome.assert_not_called()
        adapters._call_guarded(MODEL_NAME, "prompt", _no_sub=True)
        grow.assert_called_once_with(WINDOW_KEY)


def test_guarded_rate_rejection_without_admission_does_not_invent_load():
    failure = {"executor": LANE_NAME, "error": "rate limited", "status_code": RATE_LIMIT_STATUS,
               "error_code": "1302"}
    success = {"executor": LANE_NAME, "error": None, "text": "ok", "out_tok": 1, "finish_reason": "stop"}
    with patch.object(adapters, "provider_for", return_value=VENDOR_NAME), \
         patch.object(adapters, "_input_fits", return_value=(True, "")), \
         patch.object(adapters, "output_budget", return_value=100), \
         patch.object(adapters, "call", side_effect=[failure] + [success] * STANDIN_CALLS):
        dispatch.reset_connection_window(WINDOW_KEY)
        adapters._call_guarded(MODEL_NAME, "prompt", _no_sub=True)
        assert dispatch.concurrency_evidence_for(WINDOW_KEY)["limit"] is None
        for _ in range(STANDIN_CALLS):
            adapters._call_guarded(MODEL_NAME, "prompt", _no_sub=True)
        assert dispatch.concurrency_evidence_for(WINDOW_KEY)["limit"] is None


def test_guarded_success_without_admission_does_not_invent_capacity():
    success = {"executor": LANE_NAME, "error": None, "text": "ok", "out_tok": 1, "finish_reason": "stop"}
    with patch.object(adapters, "provider_for", return_value=VENDOR_NAME), \
         patch.object(adapters, "_input_fits", return_value=(True, "")), \
         patch.object(adapters, "output_budget", return_value=100), \
         patch.object(adapters, "call", return_value=success):
        dispatch.reset_connection_window(WINDOW_KEY)
        for _ in range(STANDIN_CALLS):
            adapters._call_guarded(MODEL_NAME, "prompt", _no_sub=True)
        assert dispatch.concurrency_evidence_for(WINDOW_KEY)["limit"] is None


if __name__ == "__main__":
    test_guarded_lane_window_outcomes()
    test_guarded_rate_rejection_without_admission_does_not_invent_load()
    test_guarded_success_without_admission_does_not_invent_capacity()
    print("PASS")
