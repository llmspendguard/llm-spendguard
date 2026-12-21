"""Lane outcomes update the lane window instead of the metered provider window."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-window-outcomes-")
from unittest.mock import patch
import os

from spendguard import dispatch
from spendguard.generate.execution import adapters

LANE_NAME = "zai-coding"
MODEL_NAME = "zai:glm-5.3"
VENDOR_NAME = "zai"
WINDOW_KEY = f"lane:{LANE_NAME}"
RATE_LIMIT_STATUS = 429
LANE_CEILING = 4


def test_guarded_lane_window_outcomes():
    failure = {"executor": LANE_NAME, "error": "rate limited", "status_code": RATE_LIMIT_STATUS}
    success = {"executor": LANE_NAME, "error": None, "text": "ok", "out_tok": 1,
               "finish_reason": "stop"}
    with patch.object(adapters, "provider_for", return_value=VENDOR_NAME), \
         patch.object(adapters, "_input_fits", return_value=(True, "")), \
         patch.object(adapters, "output_budget", return_value=100), \
         patch.object(adapters, "call", side_effect=[failure, success]), \
         patch.object(dispatch, "shrink_connection_window") as shrink, \
         patch.object(dispatch, "grow_connection_window") as grow:
        adapters._call_guarded(MODEL_NAME, "prompt", _no_sub=True)
        shrink.assert_called_once_with(WINDOW_KEY)
        adapters._call_guarded(MODEL_NAME, "prompt", _no_sub=True)
        grow.assert_called_once_with(WINDOW_KEY)


def test_guarded_rate_rejection_updates_shared_lane_window():
    failure = {"executor": LANE_NAME, "error": "rate limited", "status_code": RATE_LIMIT_STATUS,
               "error_code": "1302"}
    success = {"executor": LANE_NAME, "error": None, "text": "ok", "out_tok": 1, "finish_reason": "stop"}
    settings = {"SPENDGUARD_DISPATCH_LANE_CONCURRENCY": str(LANE_CEILING),
                "SPENDGUARD_DISPATCH_LANE_AIMD_GROW_DEBOUNCE_MS": "0"}
    with patch.dict(os.environ, settings), patch.object(adapters, "provider_for", return_value=VENDOR_NAME), \
         patch.object(adapters, "_input_fits", return_value=(True, "")), \
         patch.object(adapters, "output_budget", return_value=100), \
         patch.object(adapters, "call", side_effect=[failure] + [success] * LANE_CEILING):
        dispatch.reset_connection_window(WINDOW_KEY)
        adapters._call_guarded(MODEL_NAME, "prompt", _no_sub=True)
        reader = dispatch._LearnedLimits()
        assert reader.for_vendor(WINDOW_KEY)["conn"] < LANE_CEILING
        for _ in range(LANE_CEILING):
            dispatch._GROW_AT.clear()
            adapters._call_guarded(MODEL_NAME, "prompt", _no_sub=True)
        assert dispatch._LearnedLimits().for_vendor(WINDOW_KEY)["conn"] == LANE_CEILING


def test_guarded_success_restores_shared_lane_window_to_ceiling():
    success = {"executor": LANE_NAME, "error": None, "text": "ok", "out_tok": 1, "finish_reason": "stop"}
    settings = {"SPENDGUARD_DISPATCH_LANE_CONCURRENCY": str(LANE_CEILING),
                "SPENDGUARD_DISPATCH_LANE_AIMD_GROW_DEBOUNCE_MS": "0"}
    with patch.dict(os.environ, settings), patch.object(adapters, "provider_for", return_value=VENDOR_NAME), \
         patch.object(adapters, "_input_fits", return_value=(True, "")), \
         patch.object(adapters, "output_budget", return_value=100), \
         patch.object(adapters, "call", return_value=success):
        dispatch.reset_connection_window(WINDOW_KEY)
        dispatch._LEARNED.learn(WINDOW_KEY, conn=1, source="test")
        for _ in range(LANE_CEILING):
            dispatch._GROW_AT.clear()
            adapters._call_guarded(MODEL_NAME, "prompt", _no_sub=True)
        assert dispatch._LearnedLimits().for_vendor(WINDOW_KEY)["conn"] == LANE_CEILING


if __name__ == "__main__":
    test_guarded_lane_window_outcomes()
    test_guarded_rate_rejection_updates_shared_lane_window()
    test_guarded_success_restores_shared_lane_window_to_ceiling()
    print("PASS")
