"""The scheduled leak refresh tolerates a stalled ledger read; interactive reads remain bounded."""
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

# The child must import spendguard only after this file creates its own home.
LEAK_DEADLINE_OWNED_HOME = "--leak-deadline-owned-home"
LEAK_DEADLINE_REEXEC_BOOTSTRAP = (
    "import os, runpy, sys; path = sys.argv.pop(1); "
    "sys.path.insert(0, os.path.dirname(os.path.abspath(path))); "
    "sys.argv[0] = path; runpy.run_path(path, run_name='__main__')"
)
if len(sys.argv) < 3 or sys.argv[-2] != LEAK_DEADLINE_OWNED_HOME:
    owned_home = tempfile.mkdtemp(prefix="leak-refresh-deadline-")
    os.environ["HOME"] = owned_home
    os.environ["SPENDGUARD_HOME"] = owned_home
    os.execv(sys.executable, [sys.executable, "-c", LEAK_DEADLINE_REEXEC_BOOTSTRAP, *sys.argv, LEAK_DEADLINE_OWNED_HOME, owned_home])
owned_home = Path(sys.argv.pop()).resolve()
sys.argv.pop()

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-leak-refresh-read-deadline-")

from spendguard import budget, config

# Fail before any ledger write if startup configuration escaped our home.
assert Path(config.db_path()).resolve().is_relative_to(owned_home)
from spendguard.analyze.reconciliation import ledger_sync
from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline

STALL_SECONDS = config.LEDGER_READ_TIME_BUDGET_S + 0.3


def test_scheduled_leak_refresh_read_deadline():
    opener = config.open_ledger_connection
    delays = iter((True, False, True))
    def stalled_open(*args, **kwargs):
        if next(delays, False):
            time.sleep(STALL_SECONDS)
        return opener(*args, **kwargs)
    with patch.object(config, "open_ledger_connection", side_effect=stalled_open), \
            patch.object(ledger_sync, "_provider_batch_by_day", return_value=({}, 0)):
        try:
            budget.by_day()
        except LedgerQueryDeadline as error:
            assert error.args and str(config.LEDGER_READ_TIME_BUDGET_S) in str(error)
        else:
            raise AssertionError("interactive read did not enforce its deadline")
        ledger_sync.run_periodic_leak_cache_refresh()


if __name__ == "__main__":
    test_scheduled_leak_refresh_read_deadline()
    print("PASS scheduled leak refresh read deadline")
