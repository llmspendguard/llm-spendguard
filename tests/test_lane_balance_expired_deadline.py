"""An already-expired pinned or vision fan must never reach admission."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-expired-lane-deadline-")

from types import SimpleNamespace
from unittest.mock import patch

from spendguard import dispatch
from spendguard.manage.routing import lane_balance

EXPIRED_DEADLINES = (0.0, -1.0)
TEST_CLOCK_NOW = 10.0
TEST_MODEL = "openai:test-model"
TEST_INTENT = "expired-admission-regression"
TEST_IMAGE = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAet"


def test_expired_pinned_and_vision_deadlines_never_admit():
    _, futures = lane_balance._fan_runtime_dependencies()
    clock = SimpleNamespace(monotonic=lambda: TEST_CLOCK_NOW)
    scenarios = (
        {"model_for": lambda task: TEST_MODEL},
        {"images_for": lambda task: [TEST_IMAGE], "vision_model": TEST_MODEL},
    )
    observed = []
    for deadline in EXPIRED_DEADLINES:
        for scenario in scenarios:
            with (patch.object(lane_balance, "_fan_runtime_dependencies", return_value=(clock, futures)),
                  patch.object(dispatch, "acquire_or_none", return_value=0) as acquire,
                  patch.object(lane_balance._execution_accessors, "resolve_call") as call):
                rows = lane_balance.bulk_delegate(["task"], TEST_INTENT, deadline_s=deadline,
                                                  force=True, **scenario)
            observed.append((rows[0].get("reason"), acquire.call_count, call.call_count))
    assert observed == [("dispatch_saturated", 0, 0)] * (len(EXPIRED_DEADLINES) * len(scenarios)), observed


if __name__ == "__main__":
    test_expired_pinned_and_vision_deadlines_never_admit()
    print("OK test_lane_balance_expired_deadline")
