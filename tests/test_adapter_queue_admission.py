"""Realtime queue admission occurs immediately before the provider write."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-adapter-queue-admission-")
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

import pytest
from spendguard import adapters, lane_queue
from spendguard.generate.execution import execution_accessors
from spendguard.manage.admission import SpendGateRefused
from spendguard.manage.token_operations import lane_recovery


@pytest.mark.parametrize("routed", [True, False])
def test_adapter_queue_admits_before_provider_and_refuses_second_write(routed):
    events = []
    class QueueRow(int):
        worker = "fixture-worker"
        lease_until = "fixture-lease"
    row = QueueRow(1)
    def admit(owned, execution_s=None):
        events.append("admit")
        return events.count("admit") == 1
    def guarded(*args, **kwargs):
        result = execution_accessors.admit_prepared_provider_call(lambda: events.append("provider"))
        assert result is None
        with pytest.raises(SpendGateRefused):
            execution_accessors.admit_prepared_provider_call(lambda: events.append("provider"))
        return {"text": None, "error": "connection lost", "reason": "broker_connection_lost_after_admission"}
    with patch.object(adapters, "_route_through_queue_enabled", return_value=True), \
         patch.object(lane_queue, "record_open", return_value=row), \
         patch.object(lane_queue, "admit_queue_owned_row", side_effect=admit, create=True), \
         patch.object(lane_queue, "record_close"), \
         patch.object(adapters, "_call_guarded", side_effect=guarded):
        result = adapters.call("openai:gpt-fixture", "fixture", intent="fixture", base_fallback=False,
                               _route=routed)
    assert events == (["admit", "provider"] if routed else ["provider"])
    assert result["reason"] == "broker_connection_lost_after_admission"


def test_adapter_recovery_preserves_admitted_failure_without_retry():
    calls = []
    def invoke():
        calls.append(True)
        return {"error": "connection lost", "reason": "provider_failed_after_admission",
                "_admitted_no_retry": True}
    with patch.object(lane_recovery, "recovery_setting", return_value=2), \
         patch.object(lane_recovery, "time", private_module_time(lane_recovery, sleep=Mock())):
        result = lane_recovery.retry_free_lane(invoke, lane_recovery.LaneRecoveryProof("fixture"))
    assert len(calls) == 1
    assert result["error"] == "connection lost"

@pytest.mark.parametrize("provider,model,key_env", [
    ("openai", "gpt-5.5", "OPENAI_API_KEY"),
    ("anthropic", "claude-sonnet-4-5", "ANTHROPIC_API_KEY"),
])
def test_adapter_disables_sdk_resubmission(provider, model, key_env, monkeypatch):
    import importlib
    import secrets
    options = []
    def client(**kwargs):
        options.append(kwargs)
        raise RuntimeError("fixture constructor stopped")
    module = importlib.import_module(provider)
    monkeypatch.setenv(key_env, secrets.token_hex())
    monkeypatch.setattr(module, "OpenAI" if provider == "openai" else "Anthropic", client)
    monkeypatch.setenv("SPENDGUARD_SDK_MAX_RETRIES", str(3))
    adapters.call(model, "fixture", max_tokens=32, base_fallback=False, _route=False)
    assert options and options[0]["max_retries"] == 0


def test_anthropic_cache_fallback_preserves_admitted_provider_failure(monkeypatch):
    import secrets
    import anthropic
    from types import SimpleNamespace

    writes = []
    first_error = "fixture provider connection lost"
    def stream(**kwargs):
        writes.append(kwargs)
        raise RuntimeError(first_error)
    monkeypatch.setenv("ANTHROPIC_API_KEY", secrets.token_hex())
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kwargs: SimpleNamespace(
        messages=SimpleNamespace(stream=stream)))
    monkeypatch.setattr(adapters, "_cacheable_system", lambda system: True)
    result = adapters.call("claude-sonnet-4-5", "fixture", system="fixture", max_tokens=32,
                           base_fallback=False, _route=False)
    assert len(writes) == 1
    assert first_error in result["error"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "--noconftest", "-o", "addopts=", "-q", "--tb=short"]))
