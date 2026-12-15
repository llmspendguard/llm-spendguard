"""Proofs for durable confirmation of detached reclaim candidates."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-home-reclaim-confirmation-")

from datetime import datetime, timezone
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from contextlib import redirect_stdout
from io import StringIO

from spendguard.platform import home_reclaim, home_reclaim_allocation_ownership as ownership
from spendguard.platform.home_reclaim_intent_journal import ReclaimIntentJournal
from spendguard.platform.home_reclaim_references import ReclaimReferenceUnknown


def proof_reclaim_confirmation_crash(change=False, confirmed=False):
    with TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        root = home / home_reclaim.RECLAIM_DEFAULT_CACHE_DIRECTORIES['distribution_wheels']['dirname']
        candidate = root / 'candidate'
        candidate.mkdir(parents=True)
        (candidate / 'leaf').write_text('old')
        now = datetime.now(timezone.utc)
        held = os.open(candidate, os.O_RDONLY)
        from spendguard.platform import home_reclaim_processing as processing
        def crash_reclaim_before_unlink(*args, **kwargs):
            raise KeyboardInterrupt('crash')
        target = 'reclaim_unlink_pending_tree' if confirmed else 'verify_reclaim_capture'
        module = processing if confirmed else __import__('spendguard.platform.home_reclaim_capture_gate', fromlist=[target])
        with patch.object(ownership, 'capture_reclaim_open_paths', return_value={home}), patch.object(module, target, crash_reclaim_before_unlink):
            try:
                home_reclaim.reclaim_home_artifacts(home=str(home), apply=True, now_utc=now.isoformat())
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError('expected crash')
        journal = ReclaimIntentJournal(home, now, home_reclaim.HomeReclaimRefusal)
        assert bool(journal.entries[0].get('confirmed')) == confirmed
        if change:
            fd = os.open('new', os.O_WRONLY | os.O_CREAT, 0o600, dir_fd=held)
            os.close(fd)
        os.close(held)
        from spendguard.platform import home_reclaim_capture_gate as gate
        with patch.object(ownership, 'capture_reclaim_open_paths', return_value={home}), \
             patch.object(gate, 'verify_reclaim_capture', wraps=gate.verify_reclaim_capture) as verify:
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True, now_utc=now.isoformat())
        assert verify.called != confirmed, report
        if change:
            assert (candidate / 'new').exists() and (candidate / 'leaf').exists(), report
            assert report['refusals'] or report['failures'], report
        else:
            assert not candidate.exists() and not Path(journal.entries[0]['pending']).exists(), report


def proof_reclaim_unconfirmed_walk_refused():
    with TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        candidate = home / 'candidate'
        candidate.mkdir()
        (candidate / 'leaf').write_text('keep')
        journal = ReclaimIntentJournal(home, datetime.now(timezone.utc), home_reclaim.HomeReclaimRefusal)
        pending = journal.pending_path(candidate)
        journal.record_reclaim_intent(candidate, pending)
        candidate.rename(pending)
        try:
            ownership.reclaim_unlink_pending_tree(pending)
        except ReclaimReferenceUnknown:
            pass
        else:
            raise AssertionError('unconfirmed walk accepted')
        assert (pending / 'leaf').read_text() == 'keep'


def proof_reclaim_legacy_entry_restored():
    from spendguard.platform.home_reclaim_confirmation import recover_unconfirmed_reclaim_entries
    with TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        candidate = home / 'candidate'
        candidate.mkdir()
        (candidate / 'leaf').write_text('keep')
        journal = ReclaimIntentJournal(home, datetime.now(timezone.utc), home_reclaim.HomeReclaimRefusal)
        pending = journal.pending_path(candidate)
        journal.record_reclaim_intent(candidate, pending)
        candidate.rename(pending)
        _, refusals, failures = recover_unconfirmed_reclaim_entries(journal, None, True, None)
        assert (candidate / 'leaf').read_text() == 'keep' and not pending.exists()
        assert not failures and any('journaled before capture records existed; restored' in item['reason'] for item in refusals)
        assert not journal.entries


def proof_reclaim_restored_refusal_is_printed():
    from spendguard.platform import home_reclaim_capture_gate as gate
    from spendguard.platform.home_reclaim_references import ReclaimReferenceRefusal
    with TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        candidate = home / home_reclaim.RECLAIM_DEFAULT_CACHE_DIRECTORIES['distribution_wheels']['dirname'] / 'candidate'
        candidate.mkdir(parents=True)
        (candidate / 'leaf').write_text('keep')
        with patch.object(ownership, 'capture_reclaim_open_paths', return_value={home}), \
             patch.object(gate, 'verify_reclaim_capture', side_effect=KeyboardInterrupt):
            try:
                home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError('capture did not interrupt')
        output = StringIO()
        with patch.object(ownership, 'capture_reclaim_open_paths', return_value={home}), \
             patch.object(gate, 'verify_reclaim_capture', return_value=ReclaimReferenceRefusal('decided refusal')), \
             redirect_stdout(output):
            status = home_reclaim.run_home_reclaim_cli(home=str(home), apply=True)
        assert status == 0 and (candidate / 'leaf').read_text() == 'keep'
        assert 'REFUSED ' in output.getvalue() and 'decided refusal' in output.getvalue()


if __name__ == '__main__':
    proof_reclaim_legacy_entry_restored()
    proof_reclaim_confirmation_crash()
    proof_reclaim_confirmation_crash(change=True)
    proof_reclaim_unconfirmed_walk_refused()
    proof_reclaim_confirmation_crash(confirmed=True)
    proof_reclaim_restored_refusal_is_printed()
    print('OK s1-4a s1-4b s1-6 s1-7')
