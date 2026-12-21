"""Offline regression for balance routing and lane decision accounting."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-balance-lane-routing-decision-")

from unittest.mock import patch

from spendguard.analyze.treasury import balances
from spendguard.generate.execution import vendor_call
from spendguard.manage.admission import LaneUnavailableRefusal
from spendguard.store.call_corpus import call_corpus_accessors


TEST_MODEL = "openai:example-model"
TEST_INTENT = "example:intent"
TEST_BALANCE = {"available": 4, "currency": "USD", "expiring": None, "note": None}


def test_balance_read_uses_lane_schema_validation():
    from spendguard.manage.admission import admission_accessors

    with (patch.object(admission_accessors, "resolve_ready_meta_model", return_value=TEST_MODEL),
          patch.object(balances._execution_accessors, "resolve_call", return_value={"text": __import__("json").dumps(TEST_BALANCE)}) as call):
        assert balances.extract_available("example", {"balance": 4}) == TEST_BALANCE
        assert call.call_args.kwargs.get("schema") is None
        assert __import__("json").dumps(balances._BALANCE_SCHEMA) in call.call_args.args[1]
        assert call.call_args.kwargs["no_metered_fallback"] is True


def test_balance_read_rejects_invalid_reply_and_names_missing_balance():
    from spendguard.manage.admission import admission_accessors

    with (patch.object(admission_accessors, "resolve_ready_meta_model", return_value=TEST_MODEL),
          patch.object(balances._execution_accessors, "resolve_call", return_value={"text": '{"available": "wrong"}'})):
        result = balances.extract_available("example", {})
        assert result["available"] is None
        assert result["note"]
    with (patch.object(admission_accessors, "resolve_ready_meta_model", return_value=TEST_MODEL),
          patch.object(balances._execution_accessors, "resolve_call", return_value={"text": '{"available": null, "currency": null}'})):
        result = balances.extract_available("example", {})
        assert result["available"] is None
        assert result["note"]


def test_unknown_balance_names_why_it_is_unknown():
    with (patch.object(balances, "_endpoints", return_value={}),
          patch.object(balances, "_declared", return_value={}),
          patch.object(balances, "_load_cache", return_value={}),
          patch.object(balances, "fetch_balance_raw", return_value=None)):
        result = balances.vendor_balance("example", refresh=True)
        assert result["available"] is None
        assert result.get("_note")


def test_schema_routing_decision_is_not_lane_failure_and_keeps_identity():
    with (patch("spendguard.analyze.measurement.record_decision") as record,
          patch.object(call_corpus_accessors, "resolve_calls_current", return_value={"intent": TEST_INTENT})):
        try:
            vendor_call._record_lane_metering_transition("codex", "strict schema requires metered dispatch", TEST_MODEL)
        except LaneUnavailableRefusal:
            pass
        else:
            raise AssertionError("the metered dispatch must still be refused without authorization")
        decision = record.call_args.kwargs
        assert decision["basis"] == "routing_decision"
        assert decision["requested_model"] == TEST_MODEL.split(":", 1)[1]
        assert decision["intent"] == TEST_INTENT


if __name__ == "__main__":
    test_balance_read_uses_lane_schema_validation()
    test_balance_read_rejects_invalid_reply_and_names_missing_balance()
    test_unknown_balance_names_why_it_is_unknown()
    test_schema_routing_decision_is_not_lane_failure_and_keeps_identity()
