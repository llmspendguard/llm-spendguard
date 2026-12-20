"""Snapshot owner locking distinguishes contention from infrastructure failure."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import errno
import fcntl
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.platform import full_snapshot_retention as retention


def test_snapshot_owner_lock_reports_failure_and_contention():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        lock = home / "owner.lock"
        for error in (OSError(errno.EIO, "lock I/O error"), OSError(errno.ENOLCK, "lock unavailable")):
            with patch.object(fcntl, "flock", side_effect=error):
                try:
                    retention.acquire_background_owner_file_lock(lock)
                except retention.BackgroundOwnerLockError as raised:
                    assert str(error) in str(raised)
                else:
                    raise AssertionError("lock mechanism failure must raise")
        with patch.object(fcntl, "flock", side_effect=BlockingIOError(errno.EAGAIN, "busy")):
            assert retention.acquire_background_owner_file_lock(lock) is None
        with patch.dict(sys.modules, {"fcntl": None}):
            try:
                retention.acquire_background_owner_file_lock(lock)
            except retention.BackgroundOwnerLockError:
                pass
            else:
                raise AssertionError("missing fcntl must raise")



if __name__ == "__main__":
    test_snapshot_owner_lock_reports_failure_and_contention()
