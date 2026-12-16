"""Restore must preserve recreated destinations and return modified pending data."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-home-reclaim-s2-restore-")

from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from spendguard.platform import home_reclaim, home_reclaim_allocation_ownership as ownership
from spendguard.platform.home_reclaim_intent_journal import ReclaimIntentJournal
from spendguard.platform.home_reclaim_references import RECLAIM_RESTORE_BLOCKED, ReclaimReferenceUnknown


def proof_reclaim_s2_recreated_destination():
    with TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        original = home / 'item'
        original.mkdir()
        journal = ReclaimIntentJournal(home, datetime.now(timezone.utc), home_reclaim.HomeReclaimRefusal)
        pending = journal.pending_path(original)
        journal.record_reclaim_intent(original, pending)
        original.rename(pending)
        from spendguard.platform import home_reclaim_exclusive_rename as exclusive
        original_rename = exclusive.reclaim_rename_without_replacement
        def recreate_before_rename(source, target):
            original.mkdir()
            return original_rename(source, target)
        with patch.object(ownership, 'capture_reclaim_open_paths', return_value=ReclaimReferenceUnknown('unavailable')):
            with patch.object(exclusive, 'reclaim_rename_without_replacement', recreate_before_rename):
                try:
                    ownership.reclaim_verify_detached_open_paths(pending, journal, 'unused')
                except ReclaimReferenceUnknown as error:
                    assert str(original) in str(error) and str(pending) in str(error)
        assert original.is_dir() and pending.is_dir()
        assert journal.entries[0]['state'] == RECLAIM_RESTORE_BLOCKED


def proof_reclaim_s2_modified_blocked():
    with TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        original = home / 'distribution-wheels' / 'item'
        original.mkdir(parents=True)
        journal = ReclaimIntentJournal(home, datetime.now(timezone.utc), home_reclaim.HomeReclaimRefusal)
        pending = journal.pending_path(original)
        journal.record_reclaim_intent(original, pending, 'distribution_wheels')
        original.rename(pending)
        journal.set_reclaim_state(pending, RECLAIM_RESTORE_BLOCKED)
        (pending / 'new').write_text('owner data')
        with patch.object(ownership, 'capture_reclaim_open_paths', return_value=set()):
            home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
        assert (original / 'new').read_text() == 'owner data'
        assert not pending.exists()


if __name__ == '__main__':
    proof_reclaim_s2_recreated_destination()
    proof_reclaim_s2_modified_blocked()
    print('OK s2-1 s2-2')
