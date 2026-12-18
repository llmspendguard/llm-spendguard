"""Fingerprint-only corrections require a snapshot and a stable locked plan."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-reattribution-snapshot-plan-")
import os
import sqlite3
import tempfile
from unittest.mock import patch

TEST_VENDOR = "openai"
TEST_ACTUAL_VENDOR = "moonshot"
TEST_MODEL = "kimi-k3"
TEST_FINGERPRINT = "test-fingerprint"
CONCURRENT_FINGERPRINT = "changed-during-snapshot"

with tempfile.TemporaryDirectory(prefix="spendguard-agent-reattribution-test-") as home:
    os.environ["SPENDGUARD_HOME"] = home
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    from spendguard import budget, config
    from spendguard.manage.admission import admission_accessors
    from spendguard.store.money_ledger.ledger import SpendLedger
    from spendguard.ledger_writer import run_ledger_write, current_ledger_writer_connection

    budget.record_charge(provider=TEST_ACTUAL_VENDOR, model=TEST_MODEL, kind="realtime", cost=1)
    event = budget._ledger().query(where={"model": TEST_MODEL})[0]
    event_id = event["id"]

    def stamp_test_fingerprint():
        current_ledger_writer_connection().execute(
            "UPDATE spend_events SET key_fp=? WHERE id=?", (TEST_FINGERPRINT, event_id))

    run_ledger_write(stamp_test_fingerprint)
    snapshots = []

    def observe_reattribution_snapshot(**kwargs):
        with sqlite3.connect(config.db_path()) as conn:
            value = conn.execute("SELECT key_fp FROM spend_events WHERE id=?", (event_id,)).fetchone()[0]
        snapshots.append(value)
        return kwargs.get("reason")

    with patch.object(config, "key_fingerprint", side_effect=lambda vendor: TEST_FINGERPRINT if vendor == TEST_VENDOR else ""), \
         patch.object(admission_accessors, "resolve_snapshot", side_effect=observe_reattribution_snapshot):
        budget.reattribute_providers(apply=True)
        assert snapshots == [TEST_FINGERPRINT], snapshots
        assert budget._ledger().get(event_id)["key_fp"] == ""
        snapshots.clear()
        budget.reattribute_providers(apply=True)
        assert not snapshots, snapshots
        run_ledger_write(stamp_test_fingerprint)

        def change_reattribution_during_snapshot(**kwargs):
            with sqlite3.connect(config.db_path()) as conn:
                conn.execute("UPDATE spend_events SET key_fp=? WHERE id=?", (CONCURRENT_FINGERPRINT, event_id))

        with patch.object(admission_accessors, "resolve_snapshot", side_effect=change_reattribution_during_snapshot):
            try:
                budget.reattribute_providers(apply=True)
            except RuntimeError as error:
                assert "changed during snapshot" in str(error)
            else:
                raise AssertionError("concurrent change was accepted")
        assert budget._ledger().get(event_id)["key_fp"] == CONCURRENT_FINGERPRINT
        run_ledger_write(stamp_test_fingerprint)
        budget.record_charge(provider=TEST_ACTUAL_VENDOR, model=TEST_MODEL, kind="realtime", cost=2)
        second_id = next(row["id"] for row in budget._ledger().query(where={"model": TEST_MODEL})
                         if row["id"] != event_id)
        run_ledger_write(lambda: current_ledger_writer_connection().execute(
            "UPDATE spend_events SET key_fp=? WHERE id=?", (TEST_FINGERPRINT, second_id)))
        original_update = SpendLedger.update
        attempted_updates = []

        def fail_second_reattribution_update(ledger, *args, **kwargs):
            attempted_updates.append(args[0])
            if len(attempted_updates) == 2:
                raise RuntimeError("injected update failure")
            return original_update(ledger, *args, **kwargs)

        with patch.object(SpendLedger, "update", new=fail_second_reattribution_update):
            try:
                budget.reattribute_providers(apply=True)
            except RuntimeError as error:
                assert str(error) == "injected update failure"
            else:
                raise AssertionError("injected update failure was swallowed")
        assert len(attempted_updates) == 2
        assert all(budget._ledger().get(eid)["key_fp"] == TEST_FINGERPRINT for eid in (event_id, second_id))
    print("OK test_reattribution_snapshot_plan: snapshot before write, no-op skips snapshot, "
          "stale plan rejected, partial failure rolled back")
