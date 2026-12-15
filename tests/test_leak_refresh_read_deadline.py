"""The scheduled leak refresh tolerates a stalled ledger read; interactive reads remain bounded."""
import os
import sys
import tempfile
import time
from unittest.mock import patch

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="leak-refresh-deadline-")
    os.environ["HOME"] = os.environ["SPENDGUARD_HOME"]
    os.execv(sys.executable, [sys.executable] + sys.argv)

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-leak-refresh-read-deadline-")

from spendguard import budget, config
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
