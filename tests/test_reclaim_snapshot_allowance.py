"""Scheduled snapshots are bounded and only captured for actual work."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import os
import select
import subprocess
import shlex
import shutil
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from _runner_budget_calibration import scaled_test_hang_guard_seconds
from spendguard.platform import home_reclaim
from spendguard.platform import home_reclaim_allocation_ownership as ownership
from spendguard.platform.home_reclaim_handle_walk import ReclaimTickDeferred

SNAPSHOT_ALLOWANCE_SECONDS = 5.0
RECLAIM_CHILD_READY_SIGNAL = b"ready\n"


def test_reclaim_empty_tick_skips_open_snapshot():
    with tempfile.TemporaryDirectory() as scratch, \
            patch.object(ownership, "capture_reclaim_budgeted_open_paths", side_effect=AssertionError("unexpected snapshot")):
        report = home_reclaim.reclaim_home_artifacts(home=scratch, apply=True, _scheduled=True,
                                                     _deadline_at=None)
    assert report.get("status") != "deferred"


def test_reclaim_open_snapshot_timeout_is_named_deferral():
    with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("lsof", SNAPSHOT_ALLOWANCE_SECONDS)):
        try:
            ownership.capture_reclaim_open_paths("lsof", deadline_at=time.monotonic() + SNAPSHOT_ALLOWANCE_SECONDS)
        except ReclaimTickDeferred as error:
            assert str(error) == "open-files snapshot exceeded its allowance"
        else:
            raise AssertionError("snapshot timeout must defer the tick")



def test_reclaim_timed_out_child_is_reaped_and_candidate_survives():
    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch)
        candidate = home / "candidate"
        candidate.write_text("preserve")
        pidfile = home / "child.pid"
        ready_pipe = home / "child.ready"
        hold_pipe = home / "child.hold"
        os.mkfifo(ready_pipe)
        os.mkfifo(hold_pipe)
        executable = home / "fake-lsof"
        executable.write_text(f"#!{shutil.which('sh')}\n"
                              f"echo $$ > {shlex.quote(str(pidfile))}\n"
                              f"echo ready > {shlex.quote(str(ready_pipe))}\n"
                              f"read ignored < {shlex.quote(str(hold_pipe))}\n")
        executable.chmod(0o700)
        settings = home_reclaim._reclaim_setting

        def configured_setting(key, default, configured_home):
            if key == "lsof_executable":
                return str(executable)
            if key == "lsof_reserve_seconds":
                return 0.0
            return settings(key, default, configured_home)

        original_popen = subprocess.Popen

        class ReclaimReadyTimeoutPopen(original_popen):
            timed_out = False

            def communicate(self, input=None, timeout=None):
                if self.timed_out:
                    return super().communicate(input=input, timeout=timeout)
                with os.fdopen(os.open(ready_pipe, os.O_RDWR | os.O_NONBLOCK), "rb", buffering=0) as ready:
                    readable, _, _ = select.select([ready], [], [], scaled_test_hang_guard_seconds())
                    assert readable, "open-file child did not signal readiness"
                    assert ready.read() == RECLAIM_CHILD_READY_SIGNAL
                assert timeout is not None and 0 < timeout <= SNAPSHOT_ALLOWANCE_SECONDS, timeout
                assert self.poll() is None, "open-file child finished before its timeout"
                self.timed_out = True
                raise subprocess.TimeoutExpired(self.args, timeout)

        with os.fdopen(os.open(hold_pipe, os.O_RDWR | os.O_NONBLOCK), "rb", buffering=0), \
                patch.object(subprocess, "Popen", ReclaimReadyTimeoutPopen), \
                patch.object(home_reclaim, "_reclaim_setting", side_effect=configured_setting), \
                patch.object(home_reclaim, "select_scheduled_state_generations",
                             return_value={"state_snapshots": [candidate]}), \
                patch.object(ownership, "_reclaim_lsof_peak_seconds", 0.0):
            report = home_reclaim.reclaim_home_artifacts(
                home=scratch, apply=True, _scheduled=True,
                _deadline_at=time.monotonic() + SNAPSHOT_ALLOWANCE_SECONDS)
        assert report["reason"] == "open-files snapshot exceeded its allowance"
        assert report["lsof_duration_seconds"] > 0
        assert candidate.read_text() == "preserve"
        try:
            os.kill(int(pidfile.read_text()), 0)
        except ProcessLookupError:
            pass
        else:
            raise AssertionError("timed-out child was not reaped")

def test_reclaim_parse_limits_paths_to_managed_roots():
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch) / "managed"
        inside = root / "inside"
        outside = root.parent / "unmanaged"
        listing = (f"f1\0tREG\0D0x1\0i1\0n{inside}\0"
                   f"f2\0tREG\0D0x1\0i2\0n{outside}\0").encode()
        old = ownership.parse_reclaim_lsof_fields(listing)
        filtered = ownership.parse_reclaim_lsof_fields(listing, roots=(root,))
        assert inside in filtered and outside not in filtered
        assert {path for path in old if isinstance(path, Path) and path.is_relative_to(root)} == {
            path for path in filtered if isinstance(path, Path)}
        assert (1, 2) in filtered  # A hard link outside the roots can still protect a managed inode.


if __name__ == "__main__":
    from _pytest_fixture_bridge import run_pytest_style
    raise SystemExit(run_pytest_style(globals()))
