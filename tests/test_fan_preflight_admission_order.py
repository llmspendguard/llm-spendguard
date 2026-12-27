"""A stalled provider preflight must not consume fan execution time."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-fan-preflight-")

from threading import Event, Thread
from unittest.mock import MagicMock, patch, sentinel
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard import adapters, vendor_call
from spendguard.generate.execution import execution_accessors

TEST_DEADLINE = 1.0
TEST_MODEL = "openai:test-model"


def test_provider_preflight_finishes_before_fan_admission():
    events = []

    def admit():
        events.append("admission")
        return True

    def preflight(*args):
        events.append("preflight")
        return "stale"

    token = execution_accessors.bulk_fan_admission_context.set((TEST_DEADLINE, admit))
    try:
        with (patch.object(adapters.config, "api_key", return_value=sentinel.api_key),
              patch.object(vendor_call, "served_check", side_effect=preflight),
              patch.object(vendor_call, "closest_served", return_value=(None, []))):
            adapters._call_once(TEST_MODEL, "prompt", max_tokens=1, _skip_lane=True)
    finally:
        execution_accessors.bulk_fan_admission_context.reset(token)
    assert events == ["preflight"], events


def test_expired_during_preflight_never_starts_provider():
    import openai

    events = []
    expired = Event()
    preflight_entered = Event()
    release_preflight = Event()
    client = MagicMock()

    def admit():
        events.append("admission")
        return not expired.is_set()

    def stalled_preflight(*args):
        events.append("preflight")
        preflight_entered.set()
        if not release_preflight.wait(scaled_test_hang_guard_seconds()):
            raise AssertionError("preflight was not released")
        return "served"

    def invoke():
        token = execution_accessors.bulk_fan_admission_context.set((TEST_DEADLINE, admit))
        try:
            try:
                adapters._call_once(TEST_MODEL, "prompt", max_tokens=1, _skip_lane=True)
            except Exception:
                pass
        finally:
            execution_accessors.bulk_fan_admission_context.reset(token)

    with (patch.object(adapters.config, "api_key", return_value=sentinel.api_key),
          patch.object(vendor_call, "served_check", side_effect=stalled_preflight),
          patch.object(openai, "OpenAI", return_value=client)):
        worker = Thread(target=invoke)
        worker.start()
        try:
            assert preflight_entered.wait(scaled_test_hang_guard_seconds())
            expired.set()
        finally:
            release_preflight.set()
            worker.join(scaled_test_hang_guard_seconds())
        assert not worker.is_alive()
    assert events == ["preflight", "admission"], events
    client.chat.completions.with_raw_response.create.assert_not_called()
    client.chat.completions.create.assert_not_called()


if __name__ == "__main__":
    test_provider_preflight_finishes_before_fan_admission()
    test_expired_during_preflight_never_starts_provider()
    print("OK test_fan_preflight_admission_order")
