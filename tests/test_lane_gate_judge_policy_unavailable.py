"""A lane gate never invents the provenance of judge-quality evidence."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-test-lane-judge-policy-")
import os
from unittest.mock import patch

from spendguard.manage.routing import lane_balance
from spendguard.manage.admission import admission_accessors
from spendguard.manage.admission.spend_refusal_error import SpendGateRefused
from spendguard.store import configuration


def test_lane_judge_policy_requires_verifiable_quality():
    values = {"eval_model": None, "eval_judge_quality_bar": None}
    with (patch.dict(os.environ, {}, clear=True),
          patch.object(configuration, "reclaim_config_value", side_effect=lambda section, key, default: values.get(key, default)),
          patch.object(lane_balance._reference_data_accessors, "resolve_lanes", return_value=["ready-lane", "offline-lane"]),
          patch.object(lane_balance._reference_data_accessors, "resolve_configured_base", side_effect=lambda lane: lane + "-model"),
          patch.object(admission_accessors, "resolve__ready", side_effect=AssertionError("readiness probe writes"))):
        assert lane_balance.resolve_lane_gate_judge("caller-judge")[0] == "caller-judge"
        values["eval_model"] = "configured-judge"
        assert lane_balance.resolve_lane_gate_judge()[0] == "configured-judge"
        values["eval_model"] = None
        for bar in (None, 0.9):
            values["eval_judge_quality_bar"] = bar
            try:
                lane_balance.resolve_lane_gate_judge()
            except SpendGateRefused as error:
                message = str(error)
                assert "ready-lane-model" in message and "unknown" in message
                assert "offline-lane-model" in message and "readiness" in message
                assert "--eval-model" in message and "gate.eval_model" in message
                assert "gate.eval_judge_quality_bar" in message
            else:
                raise AssertionError("unverified judge quality must fail closed")


if __name__ == "__main__":
    test_lane_judge_policy_requires_verifiable_quality()
