"""A fan does not dispatch after admission expiry or mislabel reacquisition."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-fan-reacquisition-")

from unittest.mock import patch

from spendguard import adapters, dispatch, lane_balance, lane_catalog, lane_bandit, lane_economics

TEST_INTENT = "fan-reacquisition-regression"
TASK_DEADLINE_S = 2.0


def test_expired_admission_never_calls_dispatch():
    with (patch.object(lane_catalog, "arms", return_value=[("test-lane", "test-model")]),
          patch.object(lane_catalog, "lane_provider", return_value="test-provider"),
          patch.object(lane_bandit, "arm_stats", return_value={}),
          patch.object(lane_economics, "prompt_lane_reserved", return_value=False),
          patch.object(adapters, "_lane_cooling", return_value=False),
          patch.object(dispatch, "lane_free", return_value=1),
          patch.object(dispatch, "_configured_lane_capacity", return_value=1),
          patch.object(dispatch, "acquire_or_none") as acquire,
          patch.object(lane_balance.FanAdmissionClock, "admission_remaining", return_value=0.0),
          patch.object(lane_balance.FanAdmissionClock, "expired", return_value=None)):
        rows = lane_balance.bulk_delegate(["task"], TEST_INTENT, force=True, deadline_s=TASK_DEADLINE_S, hedge_ms=0)
    acquire.assert_not_called()
    assert rows[0]["reason"] == "dispatch_saturated", rows


def test_reacquisition_timeout_preserves_rate_limit_cause():
    limited = {"text": None, "status_code": 429, "reason": "rate_limit", "error": "rate limited"}
    with (patch.object(dispatch, "acquire_or_none", side_effect=[0.0, None]) as acquire,
          patch.object(dispatch, "release"),
          patch.object(adapters, "call", return_value=limited) as call):
        rows = lane_balance.bulk_delegate(["task"], TEST_INTENT, force=True, deadline_s=TASK_DEADLINE_S,
                                          model_for=lambda task: "test-provider:test-model", executor="api")
    assert acquire.call_count == 2
    assert call.call_count == 1
    assert rows[0]["reason"] == "rate_limit", rows
    assert rows[0].get("outcome") != "dispatch_saturated", rows


def test_pinned_codex_admission_refusal_is_a_row():
    from spendguard.manage.admission.spend_refusal_error import SpendGateRefused

    refusal = SpendGateRefused("codex admission wait exceeded bound")
    refusal.reason = "dispatch_saturated"
    with (patch.object(dispatch, "acquire_or_none", return_value=0.0),
          patch.object(dispatch, "release"),
          patch.object(adapters, "call", side_effect=refusal)):
        rows = lane_balance.bulk_delegate(["task"], TEST_INTENT, force=True, deadline_s=TASK_DEADLINE_S,
                                          model_for=lambda task: "test-provider:test-model")
    assert rows[0]["reason"] == "dispatch_saturated", rows


def test_fallback_admission_failure_preserves_attempted_lane_cause():
    for expire_budget in (False, True):
        attempted = []

        def first_lane_misses(*args, attempted=attempted, **kwargs):
            attempted.append(True)
            return {"text": None, "reason": "lane_error", "error": "lane failed"}

        def remaining_budget(clock, expire_budget=expire_budget, attempted=attempted):
            return 0.0 if expire_budget and attempted else TASK_DEADLINE_S

        with (patch.object(lane_catalog, "arms", return_value=[("first-lane", "first-model"),
                                                                ("second-lane", "second-model")]),
              patch.object(lane_catalog, "lane_provider", return_value="test-provider"),
              patch.object(lane_bandit, "arm_stats", return_value={}),
              patch.object(lane_economics, "prompt_lane_reserved", return_value=False),
              patch.object(adapters, "_lane_cooling", return_value=False),
              patch.object(adapters, "call", side_effect=first_lane_misses),
              patch.object(dispatch, "lane_free", return_value=1),
              patch.object(dispatch, "_configured_lane_capacity", return_value=1),
              patch.object(dispatch, "acquire_or_none", side_effect=[0.0, None]) as acquire,
              patch.object(dispatch, "release"),
              patch.object(lane_balance.FanAdmissionClock, "admission_remaining", remaining_budget),
              patch.object(lane_balance.FanAdmissionClock, "expired", return_value=None)):
            rows = lane_balance.bulk_delegate(["task"], TEST_INTENT, force=True, refuse_billed=True,
                                               deadline_s=TASK_DEADLINE_S, hedge_ms=0)
        assert rows[0]["reason"] == "lane_error", rows
        assert acquire.call_count == (1 if expire_budget else 2)


if __name__ == "__main__":
    test_expired_admission_never_calls_dispatch()
    test_reacquisition_timeout_preserves_rate_limit_cause()
    test_pinned_codex_admission_refusal_is_a_row()
    test_fallback_admission_failure_preserves_attempted_lane_cause()
    print("OK test_lane_fan_admission_reacquisition")
