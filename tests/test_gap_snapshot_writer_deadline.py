"""A slow recovery snapshot must not consume the ledger writer deadline."""
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import Mock, patch

# The child must import spendguard only after this file creates its own home.
GAP_DEADLINE_OWNED_HOME = "--gap-deadline-owned-home"
GAP_DEADLINE_REEXEC_BOOTSTRAP = (
    "import os, runpy, sys; path = sys.argv.pop(1); "
    "sys.path.insert(0, os.path.dirname(os.path.abspath(path))); "
    "sys.argv[0] = path; runpy.run_path(path, run_name='__main__')"
)
if len(sys.argv) < 3 or sys.argv[-2] != GAP_DEADLINE_OWNED_HOME:
    owned_home = tempfile.mkdtemp(prefix="spendguard-gap-deadline-")
    os.environ["HOME"] = owned_home
    os.environ["SPENDGUARD_HOME"] = owned_home
    os.execv(sys.executable, [sys.executable, "-c", GAP_DEADLINE_REEXEC_BOOTSTRAP, *sys.argv, GAP_DEADLINE_OWNED_HOME, owned_home])
owned_home = Path(sys.argv.pop()).resolve()
sys.argv.pop()

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-gap-snapshot-writer-deadline-")

from spendguard import budget, config

# Fail before any ledger write if startup configuration escaped our home.
assert Path(config.db_path()).resolve().is_relative_to(owned_home)
from spendguard.reconcile_gap_ownership import migrate_reconcile_gap_provider_ownership
from spendguard.store.money_ledger import ledger_writer
from spendguard.store.spend_search.ledger_read_accessors import resolve_current_ledger_request_scope

GAP_DEADLINE_DAY = "2026-06-02"
GAP_DEADLINE_PROVIDER = "openai"
GAP_DEADLINE_AMOUNT = 1.0
GAP_DEADLINE_CLOCK_ADVANCE_MULTIPLIER = 2


def test_gap_snapshot_outside_writer_deadline():
    budget.record_reconciled(GAP_DEADLINE_DAY, GAP_DEADLINE_PROVIDER, GAP_DEADLINE_AMOUNT)
    connection = config.open_ledger_connection()
    rows = connection.execute("SELECT id FROM spend_events WHERE day=? AND provider=? AND CAST(batch_usd AS REAL)=?",
                              (GAP_DEADLINE_DAY, GAP_DEADLINE_PROVIDER, GAP_DEADLINE_AMOUNT)).fetchall()
    assert len(rows) == 1
    inserted_id = rows[0][0]
    connection.execute("UPDATE spend_events SET provider=? WHERE id=?", ("(reconciled)", inserted_id))
    connection.commit()
    clock_offset = 0.0
    snapshot_scope = None
    writer_clock = Mock(wraps=time)
    writer_clock.monotonic.side_effect = lambda: time.monotonic() + (
        clock_offset if snapshot_scope is not None and resolve_current_ledger_request_scope() is snapshot_scope else 0.0
    )
    def slow_snapshot(_reason):
        nonlocal clock_offset, snapshot_scope
        assert connection.execute("SELECT provider FROM spend_events").fetchone()[0] == "(reconciled)"
        snapshot_scope = resolve_current_ledger_request_scope()
        clock_offset += config.LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S * GAP_DEADLINE_CLOCK_ADVANCE_MULTIPLIER
    with patch.object(ledger_writer, "time", writer_clock), patch("spendguard.manage.admission.admission_accessors.resolve_snapshot_once", side_effect=slow_snapshot) as snapshot:
        assert migrate_reconcile_gap_provider_ownership()["backfilled"] == 1
        assert snapshot.call_count == 1
        assert migrate_reconcile_gap_provider_ownership()["backfilled"] == 0
        assert snapshot.call_count == 1
    assert connection.execute("SELECT provider FROM spend_events").fetchone()[0] == GAP_DEADLINE_PROVIDER
    connection.close()


if __name__ == "__main__":
    test_gap_snapshot_outside_writer_deadline()
    print("OK gap snapshot writer deadline")
