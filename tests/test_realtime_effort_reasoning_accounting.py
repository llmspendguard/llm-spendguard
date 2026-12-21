"""Regression coverage for request effort and provider-reported reasoning usage."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-realtime-effort-reasoning-accounting-")

from unittest.mock import patch

from spendguard.generate.spend_capture import realtime_spend_recorder as recorder
from spendguard.manage.admission import budget
from spendguard.store.call_corpus import calls


def test_realtime_effort_observations():
    fact = {"value": "medium", "basis": "fixture evidence"}
    with patch.object(recorder._reference_data, "model_default_effort_fact", return_value=fact):
        assert recorder._realtime_effort_observation("fixture", {}) == {
            "effort_sent": None, "effort_applied": "medium", "effort_basis": "fixture evidence", "effort_reason": None}
    with patch.object(recorder._reference_data, "model_default_effort_fact", return_value=None):
        assert recorder._realtime_effort_observation("fixture", {})["effort_reason"] == "model_default_unknown"
        assert recorder._realtime_effort_observation("fixture", {"reasoning": {"effort": "high"}})["effort_sent"] == "high"
        assert recorder._realtime_effort_observation("fixture", {"thinking": {"budget_tokens": 2048}})["effort_sent"] == '{"budget_tokens":2048}'
        both = {"thinking": {"budget_tokens": 2048}, "output_config": {"effort": "high"}}
        assert recorder._realtime_effort_observation("fixture", both)["effort_sent"] == '{"effort":"high","thinking":{"budget_tokens":2048}}'


def test_realtime_reasoning_persists():
    with patch.object(recorder._reference_data, "model_default_effort_fact", return_value=None):
        with patch.object(recorder, "_budget_record", wraps=recorder._budget_record) as budget_record, \
             patch.object(recorder._call_corpus_accessors, "resolve_calls_current", return_value={"intent": "test"}), \
             patch.object(recorder._admission_accessors, "resolve_bulkgate_note_response"):
            recorder._record_rt("fixture", {"reasoning": {"effort": "high"}}, 100, 30,
                                cost=0.01, provider="openai", reasoning_tokens=17)
            assert budget_record.call_args.kwargs["reasoning_tok"] == 17
    row = calls._calls_db().execute(
        "SELECT effort_sent, effort_applied, effort_basis, reasoning_tokens FROM calls ORDER BY rowid DESC LIMIT 1").fetchone()
    assert tuple(row) == ("high", "high", "request", 17)
    budget.record_charge("openai", "fixture", "realtime", 0.01, reasoning_tok=17)
    active_ledger = budget._ledger()
    active_ledger._restore_spend_aggregate_connection()
    active_ledger._explicit_owned_connection = True
    event_row = active_ledger._conn.execute(
        "SELECT reasoning_tok FROM spend_events WHERE model=? ORDER BY rowid DESC LIMIT 1", ("fixture",)).fetchone()
    assert event_row["reasoning_tok"] == 17


if __name__ == "__main__":
    test_realtime_effort_observations()
    test_realtime_reasoning_persists()
