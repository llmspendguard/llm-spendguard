"""Lane outcomes update the lane window instead of the metered provider window."""
from unittest.mock import patch

from spendguard import dispatch
from spendguard.generate.execution import adapters

LANE_NAME = "zai-coding"
MODEL_NAME = "zai:glm-5.3"
VENDOR_NAME = "zai"
WINDOW_KEY = f"lane:{LANE_NAME}"
RATE_LIMIT_STATUS = 429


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


if __name__ == "__main__":
    test_guarded_lane_window_outcomes()
    print("PASS")
