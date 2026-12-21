"""Admitted lane failures retain their typed, structured refusal evidence."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-admitted-lane-refusal-")

from unittest.mock import patch
from types import SimpleNamespace

import pytest
from spendguard import adapters
from spendguard import dispatch
from spendguard.manage.admission import LaneUnavailableRefusal


def test_admitted_deadline_refusal_preserves_lane_failure():
    error = "lane deadline elapsed after admission"
    lane = SimpleNamespace(TIMEOUT_S=300, run_prompt=lambda *args, **kwargs: {
        "error": error, "deadline_expired": True, "retry_after_s": 17})
    def call_admitted_lane(*args, **kwargs):
        return adapters._call_once("zai:glm-5.2", "fixture", max_tokens=300,
                                   intent="fixture", no_metered_fallback=True, _no_sub=True)
    with (patch.object(adapters, "_call_guarded", side_effect=call_admitted_lane),
          patch.object(adapters, "_lane_for", return_value=("fixture-lane", lane)),
          patch.object(adapters, "_adapter_provider_already_admitted", return_value=True),
          patch.object(adapters.config, "api_key", return_value=None),
          patch("spendguard.analyze.measurement.record_decision")):
        with pytest.raises(LaneUnavailableRefusal) as raised:
            adapters.call("zai:glm-5.2", "fixture", intent="fixture", no_metered_fallback=True,
                          base_fallback=False, _route=False)
    refusal = raised.value
    assert refusal.reason == "miss:deadline_expired"
    assert refusal.lane_error == error
    assert refusal.retry_after == 17
    assert refusal.fix and refusal.causes
    assert "metered recovery" not in str(refusal)


def test_failed_metered_recovery_preserves_original_lane_failure():
    lane_error = "lane transport failed"
    result = {"error": "metered provider failed", "executor": "api-fallback",
              "fell_from": "fixture-lane", "fell_reason": "transient",
              "_lane_failure_error": lane_error, "_lane_failure_retry_after": 17,
              "lane_recovery": [{"rung": "metered_outcome", "outcome": "failed"}]}
    from spendguard.manage.admission.spend_refusal_error import LaneRetryableRefusal
    with (patch.object(adapters, "_call_guarded", return_value=result),
          patch("spendguard.analyze.measurement.record_decision")):
        with pytest.raises(LaneRetryableRefusal) as raised:
            adapters.call("fixture:model", "fixture", intent="fixture", allow_metered_fallback=True,
                          base_fallback=False, _route=False)
    assert raised.value.reason == "miss:transient"
    assert raised.value.lane_error == lane_error
    assert raised.value.retry_after == 17
    assert "metered provider failed" in str(raised.value)


def test_caller_deadline_includes_dispatch_wait():
    now = [100.0]
    observed = []
    class ObservedDeadline(Exception):
        pass
    def admit(*args, **kwargs):
        now[0] += 7.0
        return SimpleNamespace(ok=True, shed=False, release=lambda: None)
    def guarded(*args, **kwargs):
        observed.append(kwargs["timeout_s"])
        raise ObservedDeadline
    clock = SimpleNamespace(**(vars(adapters.time) | {"monotonic": lambda: now[0]}))
    with (patch.object(adapters, "time", clock),
          patch.object(dispatch, "admit", side_effect=admit),
          patch.object(adapters, "_call_guarded", side_effect=guarded),
          patch("spendguard.analyze.measurement.record_decision")):
        with pytest.raises(ObservedDeadline):
            adapters.call("zai:glm-5.2", "fixture", intent="fixture", timeout_s=10,
                          executor="pool", governed=True, no_metered_fallback=True,
                          base_fallback=False, _route=False)
        with pytest.raises(ObservedDeadline):
            adapters.call("zai:glm-5.2", "fixture", intent="fixture", timeout_s=10,
                          executor="pool", metered_only=True, governed=True,
                          base_fallback=False, _route=False)
    assert observed == [3.0, 10]


if __name__ == "__main__":
    test_admitted_deadline_refusal_preserves_lane_failure()
    test_failed_metered_recovery_preserves_original_lane_failure()
    test_caller_deadline_includes_dispatch_wait()
    print("PASS")
