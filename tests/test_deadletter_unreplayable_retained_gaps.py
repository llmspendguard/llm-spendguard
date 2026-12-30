"""Unreplayable spool shapes remain named, byte-identical gaps."""
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

if not os.environ.get("DEADLETTER_GAP_TEST_HOME"):
    isolated = tempfile.mkdtemp(prefix="deadletter-gap-test-")
    os.environ["DEADLETTER_GAP_TEST_HOME"] = isolated
    os.environ["SPENDGUARD_HOME"] = isolated
    os.execv(sys.executable, [sys.executable, *sys.argv])
align_test_startup_home(prefix=__name__)

from spendguard import config
from spendguard.store.money_ledger.ledger import SpendLedger
from spendguard.store.money_ledger.ledger_deadletter import drain_spend_deadletter_events, LEDGER_DEADLETTER_RETRY_LIMIT
from spendguard.store.money_ledger import ledger_deadletter


RETAINED_GAP_FIXTURE_VALUE = "fixture"
RETAINED_GAP_FIXTURE_COST = "0.017"
RETAINED_GAP_FIXTURE_RESERVED = 1
RETAINED_GAP_FIXTURE_SETTLED = 2
RETAINED_GAP_FIXTURE_SEQUENCE = 1
RETAINED_GAP_FIXTURE_UNKNOWN_ROW = '{ "future_writer": true }\n'
RETAINED_GAP_FIXTURE_RETRY_SPOOL = "synthetic-retry.jsonl"
RETAINED_GAP_FIXTURE_FORMAT_SPOOL = "synthetic-format-gaps.jsonl"
RETAINED_GAP_FIXTURE_UNCONVERTIBLE_SPOOL = "synthetic-unconvertible.jsonl"
RETAINED_GAP_FIXTURE_INVALID_KIND = ["invalid"]
RETAINED_GAP_FIXTURE_ARRAY_ROW = '[1, 2]\n'
RETAINED_GAP_FIXTURE_INVALID_JSON_ROW = '{invalid\n'
RETAINED_GAP_FIXTURE_REALTIME_GAP_ROW = '{"realtime_log_gap": true}\n'


def retained_gap_review_rows(spool):
    review = spool.with_name(spool.name + ".review.jsonl")
    return [json.loads(line)["row"] for line in review.read_text().splitlines()]


def test_deadletter_unreplayable_shapes_are_named():
    home = Path(os.environ["DEADLETTER_GAP_TEST_HOME"]).resolve()
    assert Path(os.environ["SPENDGUARD_HOME"]).resolve() == home == Path(config.HOME).resolve()
    spool = home / RETAINED_GAP_FIXTURE_RETRY_SPOOL
    unknown = RETAINED_GAP_FIXTURE_UNKNOWN_ROW
    violation = {"intent": RETAINED_GAP_FIXTURE_VALUE, "model": RETAINED_GAP_FIXTURE_VALUE, "late_violation": False,
                 "reserved": RETAINED_GAP_FIXTURE_RESERVED, "settled": RETAINED_GAP_FIXTURE_SETTLED, "outcome": RETAINED_GAP_FIXTURE_VALUE}
    incomplete = json.dumps({"billed_violation_delivery_failure": {
        "violation": violation, "scope_label": RETAINED_GAP_FIXTURE_VALUE, "late": False}}) + "\n"
    charge = json.dumps({"provider": RETAINED_GAP_FIXTURE_VALUE, "model": RETAINED_GAP_FIXTURE_VALUE, "kind": RETAINED_GAP_FIXTURE_VALUE, "cost": RETAINED_GAP_FIXTURE_COST}) + "\n"
    valid_violation = {**violation, "sequence": RETAINED_GAP_FIXTURE_SEQUENCE, "scope_id": RETAINED_GAP_FIXTURE_VALUE}
    billed = json.dumps({"billed_violation_delivery_failure": {
        "violation": valid_violation, "scope_label": RETAINED_GAP_FIXTURE_VALUE, "late": False}}) + "\n"
    spool.write_text(unknown + incomplete + charge + billed)
    original = SpendLedger.record_event
    with (patch.object(SpendLedger, "record_event", autospec=True, side_effect=original) as writes,
          patch.object(config, "record_billed_scope_violation", wraps=config.record_billed_scope_violation) as billed_writes):
        first = drain_spend_deadletter_events([spool])
        assert first["errors"] == [], first
        assert first["committed"] == 2 and first["retained"] == 2
        assert spool.read_bytes() == b""
        assert retained_gap_review_rows(spool) == [unknown, incomplete]
        reasons = first["retained_reasons"]
        assert sum(reasons.values()) == 2
        assert any("provider" in reason and "future_writer" in reason for reason in reasons)
        assert any("sequence" in reason and "scope_id" in reason for reason in reasons)
        assert all("missing envelope fields: ;" not in reason for reason in reasons)
        second = drain_spend_deadletter_events([spool])
        assert second["errors"] == [] and second["committed"] == 0
        assert second["retained"] == 0 and second["retained_reasons"] == {}
        assert retained_gap_review_rows(spool) == [unknown, incomplete]
        assert writes.call_count == 1
        assert billed_writes.call_count == 1
    ledger = SpendLedger()
    try:
        assert ledger.count_events() == 1
    finally:
        if ledger._conn is not None:
            ledger._conn.close()


def test_deadletter_format_and_existing_gap_reasons():
    home = Path(os.environ["DEADLETTER_GAP_TEST_HOME"]).resolve()
    assert Path(os.environ["SPENDGUARD_HOME"]).resolve() == home == Path(config.HOME).resolve()
    spool = home / RETAINED_GAP_FIXTURE_FORMAT_SPOOL
    rows = [RETAINED_GAP_FIXTURE_ARRAY_ROW, RETAINED_GAP_FIXTURE_INVALID_JSON_ROW,
            RETAINED_GAP_FIXTURE_REALTIME_GAP_ROW,
            json.dumps({"provider": RETAINED_GAP_FIXTURE_VALUE, "model": RETAINED_GAP_FIXTURE_VALUE, "kind": RETAINED_GAP_FIXTURE_VALUE,
                        "cost": RETAINED_GAP_FIXTURE_COST, "retry_attempts": int(config._cfg_get(
                            "ledger", "deadletter_retry_limit", LEDGER_DEADLETTER_RETRY_LIMIT))}) + "\n",
            json.dumps({"billed_violation_delivery_failure": {"violation": {}}}) + "\n"]
    spool.write_text("".join(rows))
    report = drain_spend_deadletter_events([spool])
    assert report["errors"] == [] and report["retained"] == len(rows)
    assert spool.read_bytes() == b""
    assert retained_gap_review_rows(spool) == rows
    reasons = report["retained_reasons"]
    assert sum(reasons.values()) == len(rows)
    assert "invalid JSON spool line" in reasons
    assert "spool JSON value is not an object" in reasons
    assert "realtime log capture gap requires review" in reasons
    assert "retry limit exhausted; evidence retained" in reasons
    assert any("scope_label" in reason and "late" in reason and "sequence" in reason for reason in reasons)


def test_deadletter_values_that_cannot_convert_exhaust_retries():
    home = Path(os.environ["DEADLETTER_GAP_TEST_HOME"]).resolve()
    assert Path(os.environ["SPENDGUARD_HOME"]).resolve() == home == Path(config.HOME).resolve()
    spool = home / RETAINED_GAP_FIXTURE_UNCONVERTIBLE_SPOOL
    bad = {"provider": RETAINED_GAP_FIXTURE_VALUE, "model": RETAINED_GAP_FIXTURE_VALUE, "kind": RETAINED_GAP_FIXTURE_INVALID_KIND, "cost": RETAINED_GAP_FIXTURE_COST}
    good = {"provider": RETAINED_GAP_FIXTURE_VALUE, "model": RETAINED_GAP_FIXTURE_VALUE, "kind": RETAINED_GAP_FIXTURE_VALUE, "cost": RETAINED_GAP_FIXTURE_COST}
    spool.write_text(json.dumps(bad) + "\n" + json.dumps(good) + "\n")
    limit = int(config._cfg_get("ledger", "deadletter_retry_limit", LEDGER_DEADLETTER_RETRY_LIMIT))
    original = SpendLedger.record_event
    with (patch.object(SpendLedger, "record_event", autospec=True, side_effect=original) as writes,
          patch.object(ledger_deadletter, "build_spend_deadletter_event",
                       wraps=ledger_deadletter.build_spend_deadletter_event) as conversions):
        for attempt in range(1, limit + 1):
            report = drain_spend_deadletter_events([spool])
            rows = (spool.read_text().splitlines() if attempt < limit else retained_gap_review_rows(spool))
            assert len(rows) == 1
            retained = json.loads(rows[0])
            assert retained["kind"] == bad["kind"]
            assert retained["retry_attempts"] == attempt
            assert "AttributeError" in retained["retry_error"]
            assert len(report["errors"]) == 1
            assert report["committed"] == (1 if attempt == 1 else 0)
            assert report["retained"] == 1
        conversion_count = conversions.call_count
        report = drain_spend_deadletter_events([spool])
        assert report["errors"] == [] and report["committed"] == 0 and report["retained"] == 0
        assert json.loads(retained_gap_review_rows(spool)[0])["retry_attempts"] == limit
        assert conversions.call_count == conversion_count
        assert writes.call_count == 1


if __name__ == "__main__":
    from _pytest_fixture_bridge import run_pytest_style
    raise SystemExit(run_pytest_style(globals()))
