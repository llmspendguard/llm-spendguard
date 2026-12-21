"""Protected pins refuse before work; caller failures retain class and remedy."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-protected-pin-hints-")

import os
from unittest.mock import patch

from spendguard.generate.execution import adapters
from spendguard.manage.admission.spend_refusal_error import LaneUnavailableRefusal
from test_lane_failure_decision_grid import observe_lane_failure_cell


FAILURE_CASES = {
    "rate_limited": ({"status_code": 429}, "cooldown"),
    "deadline_expired": ({"deadline_expired": True}, "deadline"),
    "auth": ({"auth_confirmed": True}, "authentication"),
    "model_not_served": ({"error_code": "model_not_found"}, "probe"),
    "payload_too_large": ({"status_code": 413}, "request size"),
    "transient": ({"transport_error": True}, "cooldown"),
}


def test_protected_lane_pin_refused_before_dispatch():
    lane = adapters._LANES["openai"][0]
    with patch.object(adapters.config, "shed_lanes", return_value={lane}), patch.object(
            adapters, "_call_once", side_effect=AssertionError("lane work started")):
        try:
            adapters.call("openai:fixture-model", "fixture", executor=lane, no_substitution=True,
                          _no_guard=True)
        except LaneUnavailableRefusal as refusal:
            assert lane in str(refusal)
            assert "advisor.shed_lanes" in str(refusal)
        else:
            raise AssertionError("protected pinned lane was not refused")


def test_failure_class_and_hint_reach_caller():
    selected = os.environ.get("SG_HINT_CASE")
    for name, (evidence, hint) in FAILURE_CASES.items():
        if selected and selected != name:
            continue
        result = observe_lane_failure_cell(refuse_billed=True, queue_deadline="zero", retry_backoff="zero",
                                           executor_result=lambda evidence=evidence: {"error": "fixture", **evidence},
                                           include_call_records=True)
        assert (result["reason"], hint in (result["caller_fix"] or "")) == ("miss:" + name, True), (
            name, result["reason"], result["caller_fix"], hint)


if __name__ == "__main__":
    if os.environ.get("SG_HINT_CASE") != "pin":
        test_failure_class_and_hint_reach_caller()
    if os.environ.get("SG_HINT_CASE") in (None, "pin"):
        test_protected_lane_pin_refused_before_dispatch()
