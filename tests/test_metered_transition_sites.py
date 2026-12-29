"""Regression coverage for transition sites that must consult the metering decision."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-metered-transition-sites-")
from types import SimpleNamespace
from unittest.mock import patch

from spendguard.generate.execution import adapters, execution_accessors, lane_health, vendor_call
from spendguard.manage.token_operations import dispatch

QUOTA_REFUSAL_RETRY_SECONDS = 1
QUOTA_REFUSAL_OUTPUT_TOKENS = 1


class TransitionObserved(Exception):
    pass


def test_strict_schema_uses_plan_lane_with_local_check():
    from spendguard.analyze.measurement import guard
    from spendguard import output_contract
    lane = ("codex", SimpleNamespace(TIMEOUT_S=30,
                                    run_prompt=lambda prompt, **kwargs: {
                                        "text": "{}", "in_tok": 0, "out_tok": 0}))
    with (patch.object(adapters, "_lane_for", return_value=lane),
          patch.object(adapters, "_lane_too_big", return_value=False),
          patch.object(adapters, "_lane_model_cooling", return_value=False),
          patch.object(adapters, "schema_capability", return_value=adapters.SCHEMA_STRICT),
          patch.object(output_contract, "needs_enforcement", return_value=True),
          patch.object(guard, "record_decision"),
          patch.object(adapters, "_raise_no_metered_fallback_refusal", side_effect=TransitionObserved) as decision):
        result = adapters._call_once("openai:example", "prompt", max_tokens=1,
                                     schema={"type": "object"})
        assert result["executor"] == "codex"
        decision.assert_not_called()


def test_image_skip_consults_metering_decision():
    with (patch.object(adapters, "_executor", return_value="codex"),
          patch.object(adapters, "_raise_no_metered_fallback_refusal", side_effect=TransitionObserved) as decision):
        try:
            adapters._call_once("openai:example", "prompt", max_tokens=1, images=[{}])
        except TransitionObserved:
            assert "image" in decision.call_args.args[1]
        else:
            raise AssertionError("image lane skip bypassed the metering decision")


def test_vendor_shed_consults_metering_decision_and_releases():
    admission = SimpleNamespace(ok=True, shed=True, release=lambda: released.append(True))
    released = []
    with (patch.object(dispatch, "admit", return_value=admission),
          patch.object(execution_accessors, "resolve_output_budget", return_value=1),
          patch.object(execution_accessors, "resolve__LANES", return_value={"openai": ("codex", None)}),
          patch.object(lane_health, "_raise_no_metered_fallback_refusal", side_effect=TransitionObserved)):
        try:
            vendor_call.call("openai", "example", "prompt", deadline_s=1)
        except TransitionObserved:
            assert released
        else:
            raise AssertionError("vendor shed bypassed the metering decision")


def test_adapter_shed_consults_decision_and_releases():
    released = []
    admission = SimpleNamespace(ok=True, shed=True, release=lambda: released.append(True))
    with (patch.object(dispatch, "admit", return_value=admission),
          patch.object(adapters, "_raise_no_metered_fallback_refusal", side_effect=TransitionObserved) as decision):
        try:
            adapters.call("openai:example", "prompt", max_tokens=1, governed=True, _route=False)
        except TransitionObserved:
            assert decision.call_args.args[1] == "lane admission shed"
            assert released
        else:
            raise AssertionError("adapter shed bypassed the metering decision")


def test_unserved_pinned_and_missing_substitute_consult_decision():
    from spendguard import lane_servability
    for pinned in (True, False):
        with (patch.object(adapters, "_executor", return_value="codex"),
              patch.object(adapters._reference_data_accessors, "resolve_lane_unserved_ids", return_value=["example"]),
              patch.object(lane_servability, "lane_served_substitute", return_value=(None, "unavailable")),
              patch.object(adapters, "_raise_no_metered_fallback_refusal", side_effect=TransitionObserved) as decision):
            try:
                adapters._resolve_lane_drop_preflight("openai:example", pinned, False, False, False, None, None)
            except TransitionObserved:
                assert "unserved" in decision.call_args.args[1]
            else:
                raise AssertionError("unserved preflight bypassed the metering decision")


def test_direct_lane_skip_consults_decision():
    with (patch.object(adapters, "_lane_for", return_value=("codex", SimpleNamespace())),
          patch.object(adapters, "_executor", return_value="codex"),
          patch.object(adapters, "_lane_too_big", return_value=True),
          patch.object(adapters, "_raise_no_metered_fallback_refusal", side_effect=TransitionObserved)):
        try:
            adapters._call_once("openai:example", "prompt", max_tokens=1)
        except TransitionObserved:
            return
        raise AssertionError("direct metered transition bypassed the decision")


def test_generation_knobs_consult_decision():
    with (patch.object(adapters, "_raise_no_metered_fallback_refusal", side_effect=TransitionObserved) as decision):
        try:
            adapters.call("openai:example", "prompt", max_tokens=1, measurement=True, temperature=0)
        except TransitionObserved:
            assert "generation knobs" in decision.call_args.args[1]
        else:
            raise AssertionError("generation knobs bypassed the metering decision")


def test_failed_substitute_retries_original_free_lane():
    from spendguard.manage.routing import lane_balance
    guarded = adapters._call_guarded

    def substitute_then_original(*args, **kwargs):
        if kwargs.get("_no_sub"):
            return {"error": "offline"}
        return guarded(*args, **kwargs)

    with (patch.object(lane_balance, "route_decision", return_value=("anthropic:example", "test")),
          patch.object(lane_balance, "adapted_system_for", return_value=None),
          patch.object(adapters, "_lane_model_cool"),
          patch.object(adapters, "_call_guarded", side_effect=substitute_then_original),
          patch.object(adapters, "_call_once", return_value={"text": "ok", "error": None, "cost": 0}) as once):
        result = adapters._call_guarded("openai:example", "prompt", max_tokens=1)
        assert result["text"] == "ok"
        assert once.call_args.args[0] == "openai:example"
        assert not once.call_args.kwargs.get("_skip_lane")


def test_lane_failure_consults_decision_after_free_hold():
    from spendguard.manage.token_operations import lane_queue, lane_recovery
    lane = SimpleNamespace(run_prompt=lambda *args, **kwargs: {"error": "offline"})
    with (patch.object(adapters, "_lane_for", return_value=("codex", lane)),
          patch.object(adapters, "_lane_too_big", return_value=False),
          patch.object(adapters, "_lane_model_cooling", return_value=False),
          patch.object(adapters, "_authoritative_lane_auth_status", return_value=None),
          patch.object(adapters, "_surface_confirmed_lane_logout", return_value=False),
          patch.object(adapters, "_surface_lane_down"),
          patch.object(lane_recovery, "retry_free_lane", return_value={"error": "offline"}),
          patch.object(lane_queue, "hold_free_recovery", return_value={"error": "offline", "_free_hold": {"deadline_exhausted": True}}),
          patch.object(adapters, "_raise_no_metered_fallback_refusal", side_effect=TransitionObserved) as decision):
        try:
            adapters._call_once("openai:example", "prompt", max_tokens=1, _no_sub=True)
        except TransitionObserved:
            assert decision.call_args.args[1].startswith("miss:")
        else:
            raise AssertionError("lane failure bypassed the metering decision")


if __name__ == "__main__":
    test_strict_schema_uses_plan_lane_with_local_check()
    test_image_skip_consults_metering_decision()
    test_vendor_shed_consults_metering_decision_and_releases()
    test_adapter_shed_consults_decision_and_releases()
    test_unserved_pinned_and_missing_substitute_consult_decision()
    test_direct_lane_skip_consults_decision()
    test_generation_knobs_consult_decision()
    test_failed_substitute_retries_original_free_lane()
    test_lane_failure_consults_decision_after_free_hold()
    print("PASS: schema, image, shed, unserved, direct, generation decisions")


def test_guarded_quota_refusal_preserves_model_for_decision_and_remedy():
    from datetime import datetime, timezone
    from spendguard.manage.admission.spend_refusal_error import LaneRetryableRefusal
    from spendguard.manage.token_operations import lane_recovery

    requested_model = "openai:example"
    cooldown_time = datetime.now(timezone.utc).timestamp() + adapters._max_quota_cool_s()
    lane = SimpleNamespace(run_prompt=lambda *args, **kwargs: {"error": "quota", "retry_after_s": QUOTA_REFUSAL_RETRY_SECONDS})
    events = []
    with (patch.object(adapters, "_lane_for", return_value=("codex", lane)),
          patch.object(adapters, "_lane_too_big", return_value=False),
          patch.object(adapters, "_lane_model_cooling", return_value=False),
          patch.object(adapters, "_lane_cool"),
          patch.object(adapters._sub_guard, "on", True, create=True),
          patch.object(lane_recovery, "retry_free_lane", return_value={"error": "quota", "retry_after_s": QUOTA_REFUSAL_RETRY_SECONDS}),
          patch("spendguard.analyze.measurement.record_decision", side_effect=lambda **event: events.append(event)),
          patch("spendguard.manage.token_operations.lane_key", return_value="lane"),
          patch("spendguard.manage.token_operations.lane_model_key", return_value="model") as model_key,
          patch("spendguard.manage.token_operations.cool_until", side_effect=lambda key: cooldown_time if key == "model" else 0)):
        try:
            adapters._call_once(requested_model, "prompt", max_tokens=QUOTA_REFUSAL_OUTPUT_TOKENS, no_metered_fallback=True)
        except LaneRetryableRefusal as refusal:
            assert refusal.model == requested_model
            assert refusal.reason == "miss:rate_limited"
            assert refusal.retry_after == QUOTA_REFUSAL_RETRY_SECONDS
            assert datetime.fromtimestamp(cooldown_time, timezone.utc).isoformat() in refusal.fix
        else:
            raise AssertionError("guarded quota miss did not refuse metered fallback")
    assert events[-1]["requested_model"] == requested_model.split(":", 1)[-1]
    assert events[-1]["chosen_model"] == requested_model
    model_key.assert_called_once_with("codex", "example")


if __name__ == "__main__":
    for name, check in sorted(globals().items()):
        if name.startswith("test_") and callable(check):
            check()
