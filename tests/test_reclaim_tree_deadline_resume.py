"""Interrupted, confirmed reclamation must leave a resumable tree."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import os
from datetime import datetime, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from spendguard.platform import home_reclaim_handle_walk as walk
from spendguard.platform.home_reclaim_processing import select_reclaim_run_candidates
from spendguard.platform import home_reclaim, home_reclaim_allocation_ownership
from spendguard.platform.home_reclaim_capture_gate import capture_reclaim_eligibility
from spendguard.platform.home_reclaim_intent_journal import ReclaimIntentJournal
from spendguard.platform.home_reclaim_references import RECLAIM_REMOVING

TREE_FILE_COUNT = 12
UNIT_SECONDS = 0.04
TICK_SECONDS = 0.12
DELETIONS_BEFORE_DEADLINE = 3
BLOCK_BYTES = 512


def test_reclaim_tree_stops_and_resumes_after_deadline():
    with tempfile.TemporaryDirectory() as directory:
        pending = Path(directory) / "pending"
        pending.mkdir()
        for number in range(TREE_FILE_COUNT):
            (pending / str(number)).write_text(str(number))
        journal = SimpleNamespace(entries=[{"pending": str(pending), "confirmed": True}])
        unlink = os.unlink

        clock = SimpleNamespace(deletions=0)

        def timed_unlink(*args, **kwargs):
            clock.deletions += 1
            return unlink(*args, **kwargs)

        with (patch.object(walk.os, "unlink", side_effect=timed_unlink),
              patch.object(walk.time, "monotonic", side_effect=lambda: clock.deletions * UNIT_SECONDS)):
            _, error = walk.reclaim_handle_tree(pending, True, BLOCK_BYTES, journal,
                                                deadline_at=TICK_SECONDS)
        assert error is not None
        assert clock.deletions == DELETIONS_BEFORE_DEADLINE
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


if __name__ == "__main__":
    test_reclaim_tree_stops_and_resumes_after_deadline()
    test_scheduled_reclaim_selects_confirmed_pending_tree()
    test_scheduled_reclaim_resumes_confirmed_pending_tree()
