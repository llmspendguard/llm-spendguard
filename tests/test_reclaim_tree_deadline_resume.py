"""Interrupted, confirmed reclamation must leave a resumable tree."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import os
from datetime import datetime, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from spendguard.manage.token_operations import lane_queue
from spendguard.platform import home_reclaim_handle_walk as walk
from spendguard.platform.home_reclaim_processing import select_reclaim_run_candidates
from spendguard.platform import home_reclaim, home_reclaim_allocation_ownership
from spendguard.platform.home_reclaim_capture_gate import capture_reclaim_eligibility
from spendguard.platform.home_reclaim_intent_journal import ReclaimIntentJournal
from spendguard.platform.home_reclaim_references import RECLAIM_REMOVING

TREE_FILE_COUNT = 12
UNIT_SECONDS = 0.04
TICK_SECONDS = 0.12
BLOCK_BYTES = 512
TREE_MOCK_LSOF_RESERVE_SECONDS = 0.0
TREE_STAT_DEADLINE_SECONDS = 1.0
TREE_EXPECTED_UNLINKS = 3
TREE_CLOCK_TICK = 1


def test_reclaim_does_not_unlink_after_slow_stat_exhausts_tick():
    with tempfile.TemporaryDirectory() as directory:
        parent = Path(directory)
        target = parent / "candidate"
        target.touch()
        device = target.stat().st_dev
        descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        clock = [0.0]
        original_stat = os.stat

        def slow_stat(*args, **kwargs):
            result = original_stat(*args, **kwargs)
            clock[0] = TREE_STAT_DEADLINE_SECONDS
            return result

        try:
            with patch.object(walk, "time", SimpleNamespace(monotonic=lambda: clock[0])), \
                    patch.object(walk.os, "stat", side_effect=slow_stat), \
                    patch.object(walk.os, "unlink") as unlink:
                try:
                    walk.reclaim_handle_entry(descriptor, target.name, device,
                                              True, [0], BLOCK_BYTES, deadline_at=TREE_STAT_DEADLINE_SECONDS)
                except walk.ReclaimTickDeferred:
                    pass
                else:
                    raise AssertionError("expired stat must defer before unlink")
                unlink.assert_not_called()
        finally:
            os.close(descriptor)


def test_reclaim_tree_stops_and_resumes_after_deadline():
    with tempfile.TemporaryDirectory() as directory:
        pending = Path(directory) / "pending"
        pending.mkdir()
        for number in range(TREE_FILE_COUNT):
            (pending / str(number)).write_text(str(number))
        journal = SimpleNamespace(entries=[{"pending": str(pending), "confirmed": True}])
        unlink = os.unlink

        clock = [0.0]

        def slow_unlink(*args, **kwargs):
            clock[0] += UNIT_SECONDS
            return unlink(*args, **kwargs)

        with patch.object(walk, "time", SimpleNamespace(monotonic=lambda: clock[0])), \
                patch.object(walk.os, "unlink", side_effect=slow_unlink):
            _, error = walk.reclaim_handle_tree(pending, True, BLOCK_BYTES, journal,
                                                deadline_at=TICK_SECONDS)
        assert error is not None
        assert clock[0] == TREE_EXPECTED_UNLINKS * UNIT_SECONDS
        remaining = list(pending.iterdir())
        assert 0 < len(remaining) < TREE_FILE_COUNT
        for item in remaining:
            assert item.read_text() == item.name
        _, error = walk.reclaim_handle_tree(pending, True, BLOCK_BYTES, journal)
        assert error is None and not pending.exists()


def test_scheduled_reclaim_selects_confirmed_pending_tree():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        pending = home / "pending"
        pending.mkdir()
        journal = SimpleNamespace(entries=[{"pending": str(pending), "category": "cache",
                                            "confirmed": True, "state": RECLAIM_REMOVING}])
        policy = {"_reclaim_journal": journal, "ephemeral": {}, "caches": {"cache": {}}}
        selected = select_reclaim_run_candidates(home, policy, None, True, lambda *_args: {}, None)
        assert selected["cache"] == [pending]


def test_scheduled_reclaim_resumes_confirmed_pending_tree():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        original = home / "distribution-wheels" / "unit"
        original.mkdir(parents=True)
        (original / "remaining").write_text("retained")
        (original / "already-removed").write_text("removed")
        now = datetime.now(timezone.utc)
        policy = home_reclaim._resolved_reclaim_policy(home)
        journal = ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal)
        journal.capture_evidence = capture_reclaim_eligibility(original, "distribution_wheels", policy, now, home)
        pending = journal.pending_path(original)
        journal.record_reclaim_intent(original, pending, "distribution_wheels")
        original.rename(pending)
        journal.entries[0]["confirmed"] = True
        journal.set_reclaim_state(pending, RECLAIM_REMOVING)
        (pending / "already-removed").unlink()
        with patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths", return_value=set()):
            report = home_reclaim.run_scheduled_home_reclaim(home=home)
        assert not pending.exists(), report
        assert not ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal).entries


def test_scheduled_reclaim_defers_and_resumes_slow_confirmed_tree():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        original = home / "distribution-wheels" / "unit"
        original.mkdir(parents=True)
        for number in range(TREE_FILE_COUNT):
            (original / str(number)).write_text(str(number))
        now = datetime.now(timezone.utc)
        policy = home_reclaim._resolved_reclaim_policy(home)
        journal = ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal)
        journal.capture_evidence = capture_reclaim_eligibility(original, "distribution_wheels", policy, now, home)
        pending = journal.pending_path(original)
        journal.record_reclaim_intent(original, pending, "distribution_wheels")
        original.rename(pending)
        journal.entries[0]["confirmed"] = True
        journal.set_reclaim_state(pending, RECLAIM_REMOVING)
        unlink = os.unlink

        clock = [0]
        controlled_time = SimpleNamespace(monotonic=lambda: clock[0])

        def advance_tree_clock(*args, **kwargs):
            result = unlink(*args, **kwargs)
            if kwargs.get("dir_fd") is not None:
                clock[0] += TREE_CLOCK_TICK
            return result

        with patch("spendguard.store.configuration.home_dir", return_value=home), \
                patch.object(home_reclaim, "RECLAIM_LSOF_RESERVE_SECONDS_DEFAULT", TREE_MOCK_LSOF_RESERVE_SECONDS), \
                patch.object(home_reclaim_allocation_ownership, "_reclaim_lsof_peak_seconds", TREE_MOCK_LSOF_RESERVE_SECONDS), \
                patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths", return_value=set()), \
                patch.object(home_reclaim, "time", controlled_time), \
                patch.object(home_reclaim_allocation_ownership, "time", controlled_time), \
                patch.object(walk, "time", controlled_time), \
                patch("spendguard.platform.home_reclaim_scan.time", controlled_time), \
                patch("spendguard.platform.home_reclaim_manifest_evidence.time", controlled_time), \
                patch("spendguard.platform.home_reclaim_manifest_removal.time", controlled_time), \
                patch.object(walk.os, "unlink", side_effect=advance_tree_clock):
            report = lane_queue.run_recorded_background_maintenance(
                "home_reclaim", lambda: home_reclaim.run_scheduled_home_reclaim(
                    home=home, deadline_at=TREE_EXPECTED_UNLINKS * TREE_CLOCK_TICK))
            outcome = lane_queue.read_background_maintenance_status()["latest"]["home_reclaim"]
            assert report["status"] == "deferred"
            assert outcome["result"]["status"] == "deferred" and outcome["error"] is None
            assert ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal).entries[0]["state"] == RECLAIM_REMOVING
            assert clock[0] == TREE_EXPECTED_UNLINKS * TREE_CLOCK_TICK, clock[0]
            assert 0 < len(list(pending.iterdir())) < TREE_FILE_COUNT
            assert len(list(pending.iterdir())) == TREE_FILE_COUNT - TREE_EXPECTED_UNLINKS
        with patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths", return_value=set()):
            home_reclaim.run_scheduled_home_reclaim(home=home)
        assert not pending.exists()
        assert not ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal).entries


if __name__ == "__main__":
    test_reclaim_does_not_unlink_after_slow_stat_exhausts_tick()
    test_reclaim_tree_stops_and_resumes_after_deadline()
    test_scheduled_reclaim_selects_confirmed_pending_tree()
    test_scheduled_reclaim_resumes_confirmed_pending_tree()
    test_scheduled_reclaim_defers_and_resumes_slow_confirmed_tree()
