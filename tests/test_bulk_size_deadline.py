"""Bulk lane deadline must grow with task size and honor its configured ceiling."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-bulk-size-deadline-")
from unittest.mock import patch
from spendguard.manage.routing import lane_balance

BASE_SECONDS = 120.0
CEILING_SECONDS = 500.0
TOKENS_PER_SECOND = 20.0
SHORT_TOKENS = 100
LONG_TOKENS = 4000
OVERSIZE_TOKENS = 100000


def test_bulk_lane_deadline_scales_and_caps():
    def count_tokens(text, model):
        return int(text)

    def setting(section, key, default=None):
        values = {"bulk_lane_tokens_per_second": {"test-lane": TOKENS_PER_SECOND},
                  "bulk_deadline_ceiling_s": CEILING_SECONDS}
        return values.get(key, default)

    with (patch.object(lane_balance.config, "_cfg_get", side_effect=setting),
          patch.object(lane_balance._execution_accessors, "resolve__count_tokens", side_effect=count_tokens),
          patch.object(lane_balance._execution_accessors, "resolve_deadline_for", return_value=(BASE_SECONDS, "caller"))):
        short = lane_balance._bulk_sized_lane_deadline("test-lane", "test:model", str(SHORT_TOKENS), "intent", BASE_SECONDS)
        long = lane_balance._bulk_sized_lane_deadline("test-lane", "test:model", str(LONG_TOKENS), "intent", BASE_SECONDS)
        oversize = lane_balance._bulk_sized_lane_deadline("test-lane", "test:model", str(OVERSIZE_TOKENS), "intent", BASE_SECONDS)
    assert BASE_SECONDS < short < long < oversize == CEILING_SECONDS


def test_bulk_size_deadline_reaches_dispatch_and_fan():
    from spendguard import adapters, dispatch, lane_catalog, lane_bandit, lane_economics

    seen = {}
    def fake_call(model, prompt, **kwargs):
        seen["call"] = kwargs["timeout_s"]
        return {"text": "served", "cost": 0.0, "model": model, "executor": "test-lane"}

    original_bound = lane_balance._bulk_fan_coordinator_bound_s
    def capture_bound(seconds, count, workers):
        seen["fan"] = seconds
        return original_bound(seconds, count, workers)

    with (patch.object(lane_catalog, "arms", return_value=[("test-lane", "test-model")]),
          patch.object(lane_catalog, "lane_provider", return_value="test-provider"),
          patch.object(lane_bandit, "arm_stats", return_value={}),
          patch.object(lane_bandit, "_arm_cooling", return_value=False),
          patch.object(lane_economics, "prompt_lane_reserved", return_value=False),
          patch.object(adapters, "_lane_cooling", return_value=False),
          patch.object(adapters, "call", side_effect=fake_call),
          patch.object(dispatch, "lane_free", return_value=1),
          patch.object(dispatch, "acquire_or_none", return_value=0),
          patch.object(dispatch, "release"),
          patch.object(lane_balance, "_bulk_sized_lane_deadline", return_value=CEILING_SECONDS, create=True),
          patch.object(lane_balance, "_bulk_fan_coordinator_bound_s", side_effect=capture_bound)):
        rows = lane_balance.bulk_delegate(["large"], "deadline-test", force=True, hedge_ms=0)
    assert rows[0]["text"] == "served"
    assert seen == {"fan": CEILING_SECONDS, "call": CEILING_SECONDS}


if __name__ == "__main__":
    test_bulk_size_deadline_reaches_dispatch_and_fan()
    test_bulk_lane_deadline_scales_and_caps()
    print("OK test_bulk_size_deadline")
