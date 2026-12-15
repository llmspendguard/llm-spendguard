"""A slow recovery snapshot must not consume the ledger writer deadline."""
import os
import sys
import tempfile
import time
from unittest.mock import patch

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-gap-deadline-")
    os.environ["SPENDGUARD_LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S"] = "0.1"
    os.execv(sys.executable, [sys.executable] + sys.argv)

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-gap-snapshot-writer-deadline-")

from spendguard import budget, config
from spendguard.reconcile_gap_ownership import migrate_reconcile_gap_provider_ownership

GAP_DEADLINE_DAY = "2026-06-02"
GAP_DEADLINE_PROVIDER = "openai"
GAP_DEADLINE_AMOUNT = 1.0
GAP_DEADLINE_SLEEP_S = config.LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S * 3


def test_gap_snapshot_outside_writer_deadline():
    budget.record_reconciled(GAP_DEADLINE_DAY, GAP_DEADLINE_PROVIDER, GAP_DEADLINE_AMOUNT)
    connection = config.open_ledger_connection()
    connection.execute("UPDATE spend_events SET provider=?", ("(reconciled)",))
    connection.commit()
    def slow_snapshot(_reason):
        assert connection.execute("SELECT provider FROM spend_events").fetchone()[0] == "(reconciled)"
        time.sleep(GAP_DEADLINE_SLEEP_S)
    with patch("spendguard.manage.admission.admission_accessors.resolve_snapshot_once", side_effect=slow_snapshot) as snapshot:
        assert migrate_reconcile_gap_provider_ownership()["backfilled"] == 1
        assert snapshot.call_count == 1
        assert migrate_reconcile_gap_provider_ownership()["backfilled"] == 0
        assert snapshot.call_count == 1
    assert connection.execute("SELECT provider FROM spend_events").fetchone()[0] == GAP_DEADLINE_PROVIDER
    connection.close()


if __name__ == "__main__":
    test_gap_snapshot_outside_writer_deadline()
    print("OK gap snapshot writer deadline")
