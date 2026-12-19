"""Session adapters share attribution-aware daily aggregation."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-session-spend-day-aggregation-")

from unittest.mock import patch

from spendguard.generate.spend_capture import claudecode, codex, session_spend_day_aggregation
from spendguard.generate.spend_capture.session_spend_day_aggregation import aggregate_session_spend_days


def test_session_spend_day_aggregation_and_adapter_delegation():
    digests = [
        {"sid": "one", "day": "2026-01-01", "project": "fallback", "model": "model", "cost": 1.25,
         "in_tok": 2, "out_tok": 3, "cached_tok": 1},
        {"sid": "two", "day": "2026-01-01", "project": "fallback", "model": "model", "cost": 0.5},
    ]
    classifications = {"one": {"org": "Org", "team": "Team", "project": "Project"},
                       "two": {"org": "", "team": "Team", "project": "Project"}}
    expected = [{"day": "2026-01-01", "provider": "provider", "model": "model", "kind": "workload",
                 "channel": "channel", "billed": False, "spend_micros": 1250000, "calls": 1,
                 "in_tokens": 2, "out_tokens": 3, "cached_in_tokens": 1, "member_ref": "member",
                 "project": "project", "team": "team", "tags": "team:team"}]
    assert aggregate_session_spend_days(digests, classifications, "member", "org", "provider", "channel") == expected
    for adapter in (claudecode, codex):
        with patch.object(session_spend_day_aggregation, "aggregate_session_spend_days", return_value=expected) as aggregate:
            with patch.object(adapter, "_session_digests", return_value=digests):
                with patch.object(adapter.config, "load_state", return_value={"cls": classifications}):
                    with patch.object(codex, "update", return_value=({"cls": classifications}, None)):
                        assert adapter.day_totals("member", "org") is expected
            assert aggregate.call_count == 1
        with patch.object(adapter, "_session_digests", return_value=digests):
            with patch.object(adapter.config, "load_state", return_value={"cls": classifications}):
                with patch.object(codex, "update", return_value=({"cls": classifications}, None)):
                    actual = adapter.day_totals("member", "org")
        channel, provider = (("claude-code", "anthropic") if adapter is claudecode else ("codex", "openai"))
        assert actual == [{**expected[0], "provider": provider, "channel": channel}]
    local_rows = aggregate_session_spend_days(digests, classifications, "member", None, "provider", "channel")
    assert local_rows[0]["calls"] == 2
    assert local_rows[0]["spend_micros"] == 1750000


if __name__ == "__main__":
    test_session_spend_day_aggregation_and_adapter_delegation()
