"""Offline period-completeness regression: provider batches are stubbed, never fetched."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-reconcile-period-standing-gap-')
import datetime
import os
import sys
import tempfile
from unittest.mock import patch
from _script_checks import capture_fake_anthropic_cache

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-period-test-")
    os.execv(sys.executable, [sys.executable, *sys.argv])

from spendguard.analyze.reconciliation import ledger_sync, reconcile_openai, reconcile_anthropic

PERIOD_START = "2026-06-02"
PERIOD_END = "2026-06-04"
EARLIER_DAY = "2026-06-01"
LATER_DAY = "2026-06-05"
ENDPOINT = "/v1/embeddings"
MODEL = "embedding-fixture"
REQUESTS = 7
PRICED_TOTAL = 12.0
failures = []


def make_period_audit_batch(batch_id, day, completed=REQUESTS):
    created = datetime.datetime.fromisoformat(day).replace(tzinfo=datetime.timezone.utc)
    return {"id": batch_id, "status": "completed", "created_at": int(created.timestamp()),
            "endpoint": ENDPOINT, "model": MODEL,
            "usage": {"input_tokens": 0, "output_tokens": 0},
            "request_counts": {"completed": completed}}


def check_period_audit(label, operation):
    try:
        operation()
        print(f"  [OK] {label}")
    except Exception as exc:
        failures.append(label)
        print(f"  [FAIL] {label}: {type(exc).__name__}: {exc}")


reconcile_openai.load_key = lambda: "fixture"
reconcile_anthropic.CACHE_PATH = os.path.join(os.environ["SPENDGUARD_HOME"], "absent-cache")


def inspect_period_audit(batches, since=PERIOD_START, until=PERIOD_END):
    reconcile_openai.fetch_batches = lambda key: batches
    return ledger_sync.audit_completeness(since=since, until=until)


def pin_standing_gap():
    result = inspect_period_audit([make_period_audit_batch("old", EARLIER_DAY),
                                   make_period_audit_batch("new", LATER_DAY)])
    assert result["complete"] is True
    assert result["openai"]["unaccounted"] == []
    gap = result["standing_gap"]
    assert gap["status"] == "evaluated"
    assert gap["count"] == 2
    assert gap["earliest_day"] == EARLIER_DAY and gap["latest_day"] == LATER_DAY
    assert gap["completed_requests"] == 2 * REQUESTS
    assert gap["provider"] == "openai"
    assert ENDPOINT in gap["endpoints"] and MODEL in gap["models"]
    assert gap["cost"] == "UNKNOWN"
    assert "no usable usage" in gap["reasons"]
    assert result["openai"]["counted_usd"] == 0
    assert "$0" not in str(gap)


def pin_period_boundary(day):
    result = inspect_period_audit([make_period_audit_batch("boundary", day)])
    assert result["complete"] is False
    assert result["openai"]["unaccounted"] == ["boundary"]


def pin_all_time():
    result = inspect_period_audit([make_period_audit_batch("old", EARLIER_DAY)], since=None, until=None)
    assert result["complete"] is False
    assert result["openai"]["unaccounted"] == ["old"]


def pin_unplaceable_batch(value, missing, since, until, reason):
    batch = make_period_audit_batch("unplaceable", PERIOD_START)
    if missing:
        del batch["created_at"]
    else:
        batch["created_at"] = value
    batch["usage"]["input_tokens"] = REQUESTS
    result = inspect_period_audit([batch], since=since, until=until)
    assert result["complete"] is False
    assert "unplaceable" in result["openai"]["error"]
    assert "created_at" in result["openai"]["error"]
    assert reason in result["openai"]["error"]
    assert "counted_usd" not in result["openai"]
    assert result["standing_gap"]["status"] == "not evaluated"


def pin_priced_batch_uses_reference_data_surface():
    from spendguard.store import reference_data

    batch = make_period_audit_batch("priced", PERIOD_START)
    batch["usage"]["input_tokens"] = REQUESTS
    with patch.object(reference_data, "batch_cost", return_value=PRICED_TOTAL) as price_batch:
        result = inspect_period_audit([batch])
    price_batch.assert_called_once_with(MODEL, REQUESTS, 0, 0)
    assert result["openai"]["counted_usd"] == PRICED_TOTAL


def pin_unpriced_batch_period_placement():
    from spendguard.store import reference_data

    old = make_period_audit_batch("old-unpriced", EARLIER_DAY)
    old["usage"]["input_tokens"] = REQUESTS
    inside = make_period_audit_batch("inside-unpriced", PERIOD_START)
    inside["usage"]["input_tokens"] = REQUESTS
    with patch.object(reference_data, "batch_cost", side_effect=ValueError("unpriced fixture")):
        outside_result = inspect_period_audit([old])
        inside_result = inspect_period_audit([inside])
    assert outside_result["complete"] is True
    assert outside_result["standing_gap"]["cost"] == "UNKNOWN"
    assert "unpriced fixture" in str(outside_result["standing_gap"]["reasons"])
    assert inside_result["complete"] is False
    assert inside_result["openai"]["error"] == "unpriced fixture"


def pin_outside_priced_batch_excluded_from_period_dollars():
    from spendguard.store import reference_data

    batch = make_period_audit_batch("old-priced", EARLIER_DAY)
    batch["usage"]["input_tokens"] = REQUESTS
    with patch.object(reference_data, "batch_cost", return_value=PRICED_TOTAL):
        result = inspect_period_audit([batch])
    assert result["complete"] is True
    assert result["openai"]["counted_usd"] == 0
    assert result["standing_gap"]["count"] == 0


def pin_non_owner_gap_not_evaluated():
    from spendguard.egress import saas_accessors
    from spendguard.analyze.reconciliation import reconcile

    with (patch.object(saas_accessors, "resolve_saas_connection", return_value={}),
          patch.object(reconcile, "owner_ok", return_value=(False, "not account owner"))):
        result = ledger_sync.reconcile_into_ledger(since=PERIOD_START)
    assert result["standing_gap"] == {"status": "not evaluated", "reason": "not the account owner"}


def pin_reconcile_does_not_sum_gap():
    from spendguard import backfill, conv
    from spendguard.analyze.reconciliation import reconcile_estimate_stage, reconcile_gap_ownership
    from spendguard.analyze.spend_reporting import spend_reporting_accessors
    from spendguard.egress import saas_accessors
    from spendguard.manage.admission import admission_accessors

    batches = [make_period_audit_batch("old", EARLIER_DAY)]
    reconcile_openai.fetch_batches = lambda key: batches
    billed = [("openai", MODEL, PRICED_TOTAL, 1, 0, PERIOD_START, "priced")]
    down = {"trued_down": 0.0, "by_model": {}, "read_gaps": {}, "unpriced_incomplete": []}
    with (patch.object(backfill, "_openai_rows", return_value=billed),
          patch.object(backfill, "_anthropic_rows", return_value=[]),
          patch.object(spend_reporting_accessors, "resolve_openai_by_day", return_value=({}, 0)),
          patch.object(reconcile_anthropic, "cost_by_day",
                       side_effect=lambda **kwargs: capture_fake_anthropic_cache(({}, {}))),
          patch.object(reconcile_gap_ownership, "migrate_reconcile_gap_provider_ownership",
                       return_value={"unowned": []}),
          patch.object(saas_accessors, "resolve_saas_connection", return_value={}),
          patch.object(ledger_sync, "true_down", return_value=down),
          patch.object(conv, "batch_project_map", return_value={}),
          patch.object(reconcile_estimate_stage, "iter_reconcile_gate_project_days", return_value=iter([])),
          patch.object(admission_accessors, "resolve_clear_reconciled"),
          patch.object(admission_accessors, "resolve_record_reconciled")):
        result = ledger_sync.reconcile_into_ledger(since=PERIOD_START)
        del batches[0]["created_at"]
        incomplete = ledger_sync.reconcile_into_ledger(since=PERIOD_START)
    assert result["complete"] is True
    assert result["provider_total"] == PRICED_TOTAL
    assert result["standing_gap"]["cost"] == "UNKNOWN"
    assert "$0" not in str(result["standing_gap"])
    assert incomplete["complete"] is False
    assert incomplete["provider_total"] is None and incomplete["ungoverned"] is None
    assert "old" in incomplete["audit"]["openai"]["error"]
    assert incomplete["standing_gap"]["status"] == "not evaluated"


check_period_audit("outside period is a named unknown standing gap", pin_standing_gap)
check_period_audit("start day is inside", lambda: pin_period_boundary(PERIOD_START))
check_period_audit("end day is inside", lambda: pin_period_boundary(PERIOD_END))
check_period_audit("all-time remains incomplete", pin_all_time)
for label, value, missing, reason in (("missing", None, True, "missing"), ("null", None, False, "null"),
                                     ("malformed", "invalid timestamp", False, "invalid timestamp"),
                                     ("non-finite", float("inf"), False, "not finite")):
    for period_label, start, end in (("bounded", PERIOD_START, PERIOD_END), ("all-time", None, None)):
        check_period_audit(f"{label} timestamp, {period_label}",
                           lambda v=value, m=missing, s=start, e=end, r=reason: pin_unplaceable_batch(v, m, s, e, r))
check_period_audit("priced batch uses the reference-data surface", pin_priced_batch_uses_reference_data_surface)
check_period_audit("unpriced batches respect period placement", pin_unpriced_batch_period_placement)
check_period_audit("outside priced batch excluded from period dollars", pin_outside_priced_batch_excluded_from_period_dollars)
check_period_audit("non-owner gap is explicitly not evaluated", pin_non_owner_gap_not_evaluated)
check_period_audit("reconciliation excludes unknown gap from total", pin_reconcile_does_not_sum_gap)
print(f"{'FAIL' if failures else 'OK'} period standing gap: {len(failures)} failure(s)")
sys.exit(bool(failures))
