"""Open-file listing timeouts must retain reclaim candidates."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from spendguard.platform import home_reclaim_allocation_ownership as ownership
from spendguard.platform.home_reclaim_references import ReclaimReferenceUnknown

TICK_START = 10.0
TICK_DEADLINE = 12.0
EXECUTABLE = "lsof"


def test_reclaim_open_listing_uses_remaining_deadline():
    timeout = subprocess.TimeoutExpired(EXECUTABLE, TICK_DEADLINE - TICK_START)
    with patch.object(ownership, "time", SimpleNamespace(monotonic=lambda: TICK_START), create=True), \
            patch("subprocess.run", side_effect=timeout) as run:
        result = ownership.capture_reclaim_open_paths(EXECUTABLE, deadline_at=TICK_DEADLINE)
    assert isinstance(result, ReclaimReferenceUnknown)
    assert run.call_args.kwargs["timeout"] == TICK_DEADLINE - TICK_START


def test_reclaim_timeout_restores_detached_candidate():
    pending = Path("pending")
    original = Path("original")
    journal = MagicMock()
    journal.original_path.return_value = original
    journal.entries = [{"pending": str(pending)}]
    journal.capture_gate_context = (None, {"_reclaim_deadline_at": TICK_DEADLINE}, None, None)
    timeout = subprocess.TimeoutExpired(EXECUTABLE, TICK_DEADLINE - TICK_START)
    with patch.object(ownership, "time", SimpleNamespace(monotonic=lambda: TICK_START), create=True), \
            patch("subprocess.run", side_effect=timeout) as run, \
            patch("spendguard.platform.home_reclaim_exclusive_rename.reclaim_rename_without_replacement") as restore:
        try:
            ownership.reclaim_verify_detached_open_paths(pending, journal, EXECUTABLE)
        except ReclaimReferenceUnknown:
            pass
        else:
            raise AssertionError("timed out listing must refuse removal")
    assert run.call_args.kwargs["timeout"] == TICK_DEADLINE - TICK_START
    restore.assert_called_once_with(pending, original)
    journal.persist.assert_called_once()
    journal.finish.assert_called_once_with(pending)


if __name__ == "__main__":
    test_reclaim_open_listing_uses_remaining_deadline()
    test_reclaim_timeout_restores_detached_candidate()
