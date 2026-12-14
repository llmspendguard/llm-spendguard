"""Stored verdicts must be structurally sound and unknown batches remain visible."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-batch-verdict-record-validation-')
import copy

from spendguard.analyze.reconciliation.batch_verdict_storage import (
    render_stored_period_batch_verdict,
)
from spendguard.analyze.reconciliation.openai_batch_completeness import summarize_openai_batch_completeness


def test_batch_verdict_requires_full_shape():
    verdict = {
        "period": {"since": None, "until": None}, "period_label": "all time",
        "openai": {"total": 0, "by_status": {}, "counted": 0, "counted_usd": 0.0,
                   "zero_cost": 0, "unaccounted": []},
        "anthropic": {"batches": 0, "counted_usd": 0.0},
        "standing_gap": {"status": "evaluated", "count": 0, "earliest_day": None,
                         "latest_day": None, "completed_requests": 0, "provider": "openai",
                         "endpoints": [], "models": [], "reasons": [], "batch_ids": [], "cost": "UNKNOWN"},
        "unaccounted_reasons": {}, "complete": True,
        "providers_evaluated": {"openai": {"status": "evaluated"},
                                "anthropic": {"status": "not evaluated", "reason": "no audit"}},
        "judged_at": "2026-12-01T00:00:00+00:00",
    }
    for field in verdict:
        malformed = copy.deepcopy(verdict)
        del malformed[field]
        rendered = render_stored_period_batch_verdict(malformed)
        assert "batch completeness: not evaluated (stored verdict unreadable)" in rendered, (field, rendered)
        assert field in rendered
        assert "evaluated providers []" in rendered
        assert "not evaluated providers: openai, anthropic" in rendered
    for field, wrong in (("complete", "true"), ("providers_evaluated", []),
                         ("period", []), ("judged_at", "bad"), ("openai", []),
                         ("anthropic", []), ("standing_gap", []), ("unaccounted_reasons", []),
                         ("period_label", [])):
        malformed = copy.deepcopy(verdict)
        malformed[field] = wrong
        rendered = render_stored_period_batch_verdict(malformed)
        assert "batch completeness: not evaluated (stored verdict unreadable)" in rendered, (field, rendered)
        assert field in rendered
    for section in ("period", "openai", "anthropic", "standing_gap"):
        for field in verdict[section]:
            malformed = copy.deepcopy(verdict)
            del malformed[section][field]
            rendered = render_stored_period_batch_verdict(malformed)
            assert "batch completeness: not evaluated (stored verdict unreadable)" in rendered, (section, field)
            assert section in rendered
            malformed = copy.deepcopy(verdict)
            malformed[section][field] = True
            rendered = render_stored_period_batch_verdict(malformed)
            assert "batch completeness: not evaluated (stored verdict unreadable)" in rendered, (section, field)
    for section, field in (("openai", "unaccounted"), ("standing_gap", "batch_ids")):
        malformed = copy.deepcopy(verdict)
        malformed[section][field] = [True]
        assert "stored verdict unreadable" in render_stored_period_batch_verdict(malformed)
    malformed = copy.deepcopy(verdict)
    del malformed["providers_evaluated"]["anthropic"]["reason"]
    assert "providers_evaluated.anthropic.reason" in render_stored_period_batch_verdict(malformed)


def test_outside_unknown_batch_without_id_is_counted():
    batch = {"status": "completed", "created_at": 0, "request_counts": {"completed": 1}}
    result, gap = summarize_openai_batch_completeness([batch], since="2026-12-01")
    assert result["unaccounted"] == []
    assert gap["count"] == 1
    assert gap["completed_requests"] == 1
    assert gap["batch_ids"] == []


if __name__ == "__main__":
    test_batch_verdict_requires_full_shape()
    test_outside_unknown_batch_without_id_is_counted()
    print("batch verdict record validation: PASS")
