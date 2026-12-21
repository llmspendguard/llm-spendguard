"""A stale judge readiness observation must be refreshed before admission."""

from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-eval-judge-readiness-")

from spendguard import lane_quota_cost  # noqa: E402
from spendguard import platform  # noqa: E402
from spendguard.manage.admission import plan_admission  # noqa: E402
from spendguard.manage.routing import lane_balance  # noqa: E402


def test_stale_eval_judge_readiness_reprobes_target():
    lane = "fixture-lane"
    model = "fixture-provider:fixture-judge"
    state = (lane, False, "2020-01-01T00:00:00+00:00", [],
             {"status": False, "fresh": False, "recorded": True})
    with (patch.object(lane_balance._execution_accessors, "resolve_provider_for", return_value="fixture-provider"),
          patch.object(lane_balance._execution_accessors, "resolve__lane_for", return_value=(lane,)),
          patch.object(lane_balance, "recorded_lane_gate_judge_state", return_value=state) as observed,
          patch.object(platform, "probe_eval_judge_readiness", return_value={"ok": True}, create=True) as probe,
          patch.object(plan_admission, "_ready", side_effect=[False, True, True]),
          patch.object(lane_balance._execution_accessors, "resolve_expire_judge_lane_marks"),
          patch.object(lane_balance._execution_accessors, "resolve__lane_model_cooling", return_value=False),
          patch.object(lane_balance._reference_data_accessors, "resolve_lane_unserved_ids", return_value=[]),
          patch.object(lane_quota_cost, "apply_anthropic_avoidance"),
          patch.object(lane_quota_cost, "measured_lane_token_cost", return_value={})):
        lane_balance._preflight_lane_gate_judge(model, deadline=123.0)
        assert probe.call_count == 1 and probe.call_args.args[0] == lane
        assert probe.call_args.kwargs["deadline"] == 123.0
        observed.return_value = (lane, True, state[2], [], {"fresh": True})
        probe.reset_mock()
        lane_balance._preflight_lane_gate_judge(model)
        assert not probe.called


def test_eval_judge_refresh_respects_caller_deadline():
    import time
    from spendguard.platform import lanes

    deadline = time.monotonic() - 1
    with patch.object(lanes, "_import_executor_module") as load:
        result = lanes.probe_eval_judge_readiness("fixture-lane", deadline=deadline)
    assert not result["ok"]
    assert not load.called


if __name__ == "__main__":
    test_stale_eval_judge_readiness_reprobes_target()
    test_eval_judge_refresh_respects_caller_deadline()
