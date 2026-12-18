"""Offline script checks for batch creation instants and explicit day resolution."""
import os
import sys
import tempfile

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="backfill-timestamp-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-backfill-timestamp-resolution-")

import json
from pathlib import Path

from spendguard import backfill, calls
import spendguard.reconcile_openai as openai_reconciliation
import spendguard.reconcile_anthropic as anthropic_reconciliation

OPENAI_EPOCH = 1700000000
OPENAI_INSTANT = "2023-11-14T22:13:20+00:00"
ANTHROPIC_CREATION = "2026-06-14T12:00:00Z"
MISPLACED_UTC_DESIGNATOR = "2026-06-14T12:00:00Z+00:00"
ANTHROPIC_INSTANT = "2026-06-14T12:00:00+00:00"
ANTHROPIC_DAY = "2026-06-14"
LEGACY_DAY = "2026-06-13"
PLAIN_DAY = "2026-06-12"
INVALID_TIMESTAMP = "2026-06-14 12:00"
LEGACY_NAIVE_INSTANT = "2026-06-14T12:00:00"
PROVIDER_OPENAI = "openai"
PROVIDER_ANTHROPIC = "anthropic"
MODEL_OPENAI = "gpt-5.5"
MODEL_ANTHROPIC = "claude-opus-4-8"
BACKFILL_CALLER = "backfill:ledger"
NEW_CACHE_INSTANT_KEY = "created_at_instant"
DAY_PREFIX_LENGTH = 10
failures = 0


def check_timestamp_backfill(label, condition):
    global failures
    if not condition:
        failures += 1
    print(f"  [{'OK' if condition else 'FAIL'}] {label}")


print("-- interpreter and timestamp contract --")
check_timestamp_backfill("import resolves inside worktree", Path(sys.argv[0]).resolve().parents[1] in Path(backfill.__file__).resolve().parents)
try:
    from spendguard.store.call_corpus import call_timestamp_resolution as timestamp_contract
except ImportError:
    timestamp_contract = None
check_timestamp_backfill("shared timestamp contract exists", timestamp_contract is not None)
if timestamp_contract:
    check_timestamp_backfill("epoch canonicalizes", timestamp_contract.canonicalize_call_creation_instant(OPENAI_EPOCH) == OPENAI_INSTANT)
    check_timestamp_backfill("RFC3339 canonicalizes", timestamp_contract.canonicalize_call_creation_instant(ANTHROPIC_CREATION) == ANTHROPIC_INSTANT)
    try:
        timestamp_contract.canonicalize_call_creation_instant(MISPLACED_UTC_DESIGNATOR)
    except ValueError:
        check_timestamp_backfill("only trailing Z is a UTC designator", True)
    else:
        check_timestamp_backfill("only trailing Z is a UTC designator", False)
    check_timestamp_backfill("instant classifies", timestamp_contract.classify_call_timestamp_resolution(OPENAI_INSTANT) == timestamp_contract.CALL_TIMESTAMP_INSTANT_RESOLUTION)
    check_timestamp_backfill("day classifies", timestamp_contract.classify_call_timestamp_resolution(LEGACY_DAY) == timestamp_contract.CALL_TIMESTAMP_DAY_RESOLUTION)
    try:
        timestamp_contract.classify_call_timestamp_resolution(INVALID_TIMESTAMP)
    except ValueError:
        check_timestamp_backfill("third shape raises", True)
    else:
        check_timestamp_backfill("third shape raises", False)

openai_reconciliation.load_key = lambda: "offline"
openai_reconciliation.fetch_batches = lambda key: [{
    "id": "timestamp-openai", "status": "completed", "model": MODEL_OPENAI,
    "usage": {"input_tokens": 1000, "output_tokens": 1}, "created_at": OPENAI_EPOCH,
}]
openai_rows = backfill._openai_rows()
check_timestamp_backfill("OpenAI row retains seven UTC-day fields", len(openai_rows[0]) == 7 and openai_rows[0][5] == OPENAI_INSTANT[:DAY_PREFIX_LENGTH])
check_timestamp_backfill("OpenAI row carries creation instant", getattr(openai_rows[0], "creation_instant", None) == OPENAI_INSTANT)
original_anthropic_rows = backfill._anthropic_rows
backfill._anthropic_rows = lambda: []
backfill.backfill(providers=(PROVIDER_OPENAI,))
backfill._anthropic_rows = original_anthropic_rows
openai_stored = calls._calls_db().execute("SELECT ts FROM calls WHERE caller=? AND provider=?", (BACKFILL_CALLER, PROVIDER_OPENAI)).fetchone()[0]
check_timestamp_backfill("OpenAI insert uses instant matching row day", openai_stored == OPENAI_INSTANT and openai_stored[:DAY_PREFIX_LENGTH] == openai_rows[0][5])

print("-- Anthropic fresh and legacy cache --")
cache_path = Path(tempfile.mkdtemp(prefix="anthropic-timestamp-cache-")) / "cache.json"
anthropic_reconciliation.CACHE_PATH = str(cache_path)
anthropic_reconciliation.list_batches = lambda key: [{
    "id": "timestamp-anthropic", "processing_status": "ended",
    "results_url": "offline-result", "created_at": ANTHROPIC_CREATION,
}]
anthropic_reconciliation._get_text = lambda url, key: json.dumps({
    "result": {"message": {"model": MODEL_ANTHROPIC,
                            "usage": {"input_tokens": 1000, "output_tokens": 1}}}
})
cache = {}
anthropic_reconciliation.refresh_cache("offline", cache)
fresh = cache["timestamp-anthropic"]
check_timestamp_backfill("Anthropic cache retains day key", fresh.get("created_at") == ANTHROPIC_DAY)
check_timestamp_backfill("Anthropic cache adds instant key", fresh.get(NEW_CACHE_INSTANT_KEY) == ANTHROPIC_INSTANT)
cache["timestamp-legacy"] = {"created_at": LEGACY_DAY, "by_model": {MODEL_ANTHROPIC: {"in": 1, "out": 1}}}
cache["timestamp-upgrade"] = {"created_at": ANTHROPIC_DAY, "cost": 3, "by_model": {MODEL_ANTHROPIC: {"in": 2, "out": 1}}}
before_upgrade = json.dumps(cache["timestamp-upgrade"], sort_keys=True)
anthropic_reconciliation.list_batches = lambda key: [{"id": "timestamp-upgrade", "created_at": ANTHROPIC_CREATION}]
anthropic_reconciliation._get_text = lambda *args: (_ for _ in ()).throw(AssertionError("unexpected results fetch"))
anthropic_reconciliation.refresh_cache("offline", cache)
upgraded = dict(cache["timestamp-upgrade"])
check_timestamp_backfill("cached batch gains instant", upgraded.pop(NEW_CACHE_INSTANT_KEY, None) == ANTHROPIC_INSTANT)
check_timestamp_backfill("cached batch fields unchanged", json.dumps(upgraded, sort_keys=True) == before_upgrade)
check_timestamp_backfill("instant upgrade persisted", json.loads(cache_path.read_text())["timestamp-upgrade"].get(NEW_CACHE_INSTANT_KEY) == ANTHROPIC_INSTANT)
cache_path.write_text(json.dumps(cache))
anthropic_reconciliation.cost_by_day = lambda since=None, strict_fetch=False, until=None: ({}, {})
anthropic_rows = backfill._anthropic_rows()
fresh_row = next(row for row in anthropic_rows if row[6] == "timestamp-anthropic")
legacy_row = next(row for row in anthropic_rows if row[6] == "timestamp-legacy")
check_timestamp_backfill("Anthropic fresh row retains seven UTC-day fields", len(fresh_row) == 7 and fresh_row[5] == ANTHROPIC_DAY)
check_timestamp_backfill("Anthropic fresh row carries instant", getattr(fresh_row, "creation_instant", None) == ANTHROPIC_INSTANT)
check_timestamp_backfill("Anthropic legacy row carries no invented time", legacy_row[5] == LEGACY_DAY and getattr(legacy_row, "creation_instant", None) is None)
backfill._openai_rows = lambda: []
backfill.backfill(providers=(PROVIDER_ANTHROPIC,))
stored = dict(calls._calls_db().execute("SELECT provider || ':' || ts, ts FROM calls WHERE caller=?", (BACKFILL_CALLER,)).fetchall())
check_timestamp_backfill("Anthropic fresh insert uses matching instant", stored.get(f"{PROVIDER_ANTHROPIC}:{ANTHROPIC_INSTANT}") == ANTHROPIC_INSTANT and ANTHROPIC_INSTANT[:DAY_PREFIX_LENGTH] == fresh_row[5])
check_timestamp_backfill("Anthropic legacy insert stays day resolution", stored.get(f"{PROVIDER_ANTHROPIC}:{LEGACY_DAY}") == LEGACY_DAY)
check_timestamp_backfill("upgraded batch inserts instant", calls._calls_db().execute(
    "SELECT COUNT(*) FROM calls WHERE provider=? AND ts=?", (PROVIDER_ANTHROPIC, ANTHROPIC_INSTANT)).fetchone()[0] == 2)
check_timestamp_backfill("absent batch declares day resolution", timestamp_contract.backfill_timestamp_fields(
    legacy_row, LEGACY_DAY)[timestamp_contract.CALL_INSERT_RESOLUTION_KEY] == timestamp_contract.CALL_TIMESTAMP_DAY_RESOLUTION)
cache["timestamp-legacy"][NEW_CACHE_INSTANT_KEY] = ANTHROPIC_INSTANT
cache_path.write_text(json.dumps(cache))
backfill.backfill(providers=(PROVIDER_ANTHROPIC,))
check_timestamp_backfill("existing batch remains day resolution", calls._calls_db().execute("SELECT COUNT(*) FROM calls WHERE ts=?", (LEGACY_DAY,)).fetchone()[0] == 1)

print("-- plain tuples and insert guard --")
backfill._anthropic_rows = lambda: [(PROVIDER_ANTHROPIC, MODEL_ANTHROPIC, 0.0, 1, 1, PLAIN_DAY, "timestamp-plain")]
backfill.backfill(providers=(PROVIDER_ANTHROPIC,))
check_timestamp_backfill("plain seven-tuple inserts its day", calls._calls_db().execute("SELECT COUNT(*) FROM calls WHERE ts=?", (PLAIN_DAY,)).fetchone()[0] == 1)
if timestamp_contract:
    declared_day_id = calls.insert(PROVIDER_OPENAI, MODEL_OPENAI, "batch", 0.0, ts=PLAIN_DAY,
                                   ts_resolution=timestamp_contract.CALL_TIMESTAMP_DAY_RESOLUTION)
    check_timestamp_backfill("declared day is accepted", calls._calls_db().execute(
        "SELECT ts FROM calls WHERE id=?", (declared_day_id,)).fetchone()[0] == PLAIN_DAY)
legacy_instant_id = calls.insert(PROVIDER_OPENAI, MODEL_OPENAI, "batch", 0.0, ts=LEGACY_NAIVE_INSTANT)
check_timestamp_backfill("legacy timezone-free instant fixture remains accepted", calls._calls_db().execute(
    "SELECT ts FROM calls WHERE id=?", (legacy_instant_id,)).fetchone()[0] == LEGACY_NAIVE_INSTANT)
try:
    calls.insert(PROVIDER_OPENAI, MODEL_OPENAI, "batch", 0.0, ts=PLAIN_DAY)
except ValueError:
    check_timestamp_backfill("undeclared day is rejected", True)
else:
    check_timestamp_backfill("undeclared day is rejected", False)
try:
    calls.insert(PROVIDER_OPENAI, MODEL_OPENAI, "batch", 0.0, ts=INVALID_TIMESTAMP)
except ValueError:
    check_timestamp_backfill("third shape insert is rejected", True)
else:
    check_timestamp_backfill("third shape insert is rejected", False)

print(f"{failures} failure(s)")
sys.exit(bool(failures))
