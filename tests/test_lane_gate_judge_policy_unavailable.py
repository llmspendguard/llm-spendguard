"""Lane gate judge selection uses the effective configured or catalog judge."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-test-lane-judge-policy-")
from unittest.mock import patch

from spendguard.manage.routing import lane_balance
from spendguard.manage import admission
from spendguard.manage.admission import billed_ceiling_scope


def test_lane_judge_policy_uses_effective_model():
    with patch.object(admission, "gate_eval_model", side_effect=lambda model: model or "catalog-judge") as resolve:
        assert lane_balance.resolve_lane_gate_judge() == ("catalog-judge", "effective")
        assert lane_balance.resolve_lane_gate_judge("caller-judge")[0] == "caller-judge"
        assert resolve.call_count == 2
    with patch.object(billed_ceiling_scope, "_gate_setting", return_value="configured-judge"):
        assert lane_balance.resolve_lane_gate_judge()[0] == "configured-judge"


if __name__ == "__main__":
    test_lane_judge_policy_uses_effective_model()
