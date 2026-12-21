"""Offline proof that lane-to-metered transitions need caller consent."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-metered-refusal-contract-")
from spendguard.generate.execution import adapters
from spendguard.manage.admission.spend_refusal_error import LaneUnavailableRefusal


def test_lane_refusal_records_decision_and_exposes_fix():
    from spendguard.analyze.measurement import guard

    events = []
    original = guard.record_decision
    guard.record_decision = lambda **event: events.append(event)
    try:
        try:
            adapters._raise_no_metered_fallback_refusal("codex", "unserved", "example")
        except LaneUnavailableRefusal as refusal:
            assert refusal.lane == "codex"
            assert refusal.model == "example"
            assert refusal.reason == "unserved"
            assert refusal.fix
        else:
            raise AssertionError("implicit metered fallback was not refused")
        adapters._raise_no_metered_fallback_refusal("codex", "unserved", "example", True)
        assert [event["basis"] for event in events] == ["lane_refusal", "lane_metered_fallback"]
    finally:
        guard.record_decision = original


if __name__ == "__main__":
    test_lane_refusal_records_decision_and_exposes_fix()
    print("PASS: lane refusal and explicit metered fallback decisions")


def test_public_pinned_unserved_requires_opt_in():
    from unittest.mock import patch
    decisions = []
    metered_calls = []
    original_decision = adapters._raise_no_metered_fallback_refusal
    def observe_decision(*args):
        decisions.append(args)
        return original_decision(*args)
    def fake_once(*args, **kwargs):
        metered_calls.append(kwargs)
        return {"text": "ok", "error": None, "cost": 0}
    with (patch.object(adapters, "_executor", return_value="codex"),
          patch.object(adapters._reference_data_accessors, "resolve_lane_unserved_ids", return_value=["example"]),
          patch.object(adapters, "_raise_no_metered_fallback_refusal", side_effect=observe_decision),
          patch.object(adapters, "_call_once", side_effect=fake_once)):
        try:
            adapters.call("openai:example", "prompt", max_tokens=10, no_substitution=True, _no_guard=True)
        except LaneUnavailableRefusal as refusal:
            assert refusal.lane == "codex" and refusal.model == "openai:example"
            assert refusal.fix
        else:
            raise AssertionError("unserved pinned call reached metered API")
        assert not metered_calls
        adapters.call("openai:example", "prompt", max_tokens=10, no_substitution=True,
                      _no_guard=True, allow_metered_fallback=True)
        assert len(metered_calls) == 1 and metered_calls[0]["_skip_lane"]
        assert [decision[3] for decision in decisions] == [False, True], decisions


if __name__ == "__main__":
    test_public_pinned_unserved_requires_opt_in()
    print("PASS: pinned unserved public call refuses without explicit opt-in")


def test_lane_refusal_remedies_follow_the_cause():
    from unittest.mock import patch
    from spendguard.generate.execution import vendor_call

    events = []
    with patch("spendguard.analyze.measurement.record_decision", side_effect=lambda **event: events.append(event)):
        for reason in ("miss:auth", "miss:lane_error", "strict schema requires metered dispatch", "cooling"):
            vendor_call._record_lane_metering_transition("codex", reason, "example", True)
    auth, error, schema, cooling = (event["why"] for event in events)
    assert "codex login" in auth
    assert "codex login" not in error and "reliability" in error
    assert "codex login" not in schema and "routing" in schema
    assert "codex login" not in cooling and "cool" in cooling


if __name__ == "__main__":
    test_lane_refusal_remedies_follow_the_cause()


def test_lane_ineligible_refusal_remedies_match_the_cause():
    from unittest.mock import patch
    from spendguard.generate.execution import vendor_call

    cases = {
        "not-eligible: image calls are not supported by subscription lanes": ("image", "metered"),
        "not-eligible: provider has no configured subscription lane": ("provider", "metered"),
        "ambient-api: executor=api does not enable codex": ("executor", "enable"),
    }
    mismatches = []
    with patch("spendguard.analyze.measurement.record_decision"):
        for reason, expected in cases.items():
            try:
                vendor_call._record_lane_metering_transition("codex", reason, "example")
            except LaneUnavailableRefusal as refusal:
                if not all(word in refusal.fix for word in expected) or "reliability" in refusal.fix:
                    mismatches.append((reason, refusal.fix))
            else:
                raise AssertionError("expected refusal")
    assert not mismatches, mismatches


def test_zero_only_calls_explain_ineligible_lane_causes():
    from unittest.mock import patch

    cases = (
        ({"images": ["image"]}, "image", "remove the image"),
        ({"executor": "api"}, "ambient-api", "enable the provider's subscription lane"),
    )
    with (patch("spendguard.analyze.measurement.record_decision"),
          patch.object(adapters, "_executor", return_value="pool")):
        for options, reason, remedy in cases:
            try:
                adapters._call_once("openai:gpt-5-mini", "prompt", max_tokens=10,
                                    no_metered_fallback=True, **options)
            except LaneUnavailableRefusal as refusal:
                assert reason in refusal.reason
                assert remedy in refusal.fix
            else:
                raise AssertionError("expected zero-only refusal")
        with patch.dict(adapters._LANES, {}, clear=True):
            try:
                adapters._call_once("openai:gpt-5-mini", "prompt", max_tokens=10,
                                    no_metered_fallback=True)
            except LaneUnavailableRefusal as refusal:
                assert "provider has no configured" in refusal.reason
                assert "provider with a subscription lane" in refusal.fix
            else:
                raise AssertionError("expected zero-only refusal")


if __name__ == "__main__":
    test_lane_ineligible_refusal_remedies_match_the_cause()
    test_zero_only_calls_explain_ineligible_lane_causes()


def test_strict_schema_refusal_names_eval_ceiling():
    from unittest.mock import patch
    from spendguard.generate.execution import vendor_call

    with patch("spendguard.analyze.measurement.record_decision"):
        try:
            vendor_call._record_lane_metering_transition(
                "codex", "strict schema requires metered dispatch", "example")
        except LaneUnavailableRefusal as refusal:
            assert "approved_eval_billed_usd" in str(refusal)
        else:
            raise AssertionError("strict schema unexpectedly reached metered dispatch")


if __name__ == "__main__":
    test_strict_schema_refusal_names_eval_ceiling()


def test_eval_plan_lane_refusal_names_ceiling():
    from unittest.mock import patch
    from spendguard.generate.execution import vendor_call
    from spendguard.manage.admission import bulkgate

    def refuse_schema(*args, **kwargs):
        assert kwargs.get("schema")
        vendor_call._record_lane_metering_transition(
            "codex", "strict schema requires metered dispatch", args[0])

    with (patch("spendguard.analyze.measurement.record_decision"),
          patch.object(bulkgate._execution_accessors, "resolve_call", side_effect=refuse_schema),
          patch.object(bulkgate, "_eval_prompt_fits", return_value=True, create=True)):
        try:
            bulkgate.eval_job("eval-refusal-proof", "Output must answer", ["answer"], model="gpt-5-nano")
        except LaneUnavailableRefusal as refusal:
            assert "approved_eval_billed_usd" in str(refusal)
        else:
            raise AssertionError("eval strict-schema refusal did not propagate")


if __name__ == "__main__":
    test_eval_plan_lane_refusal_names_ceiling()
