"""Regression proofs for journaled reclaim transitions."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-home-reclaim-journal-states-")

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import time
from unittest.mock import patch

from _filesystem_clock_tick import wait_for_filesystem_clock_past_tree

from spendguard.platform import home_reclaim, home_reclaim_intent_journal
from spendguard.platform.home_reclaim_processing import delete_reclaim_candidate


JOURNAL_CLOCK_POLL_SECONDS = 0.01


def journal_state_wait_for_tick(home, reference):
    probe = home / "clock-probe"
    try:
        while True:
            probe.write_text(str(time.time_ns()))
            if probe.stat().st_ctime_ns > reference:
                break
            time.sleep(JOURNAL_CLOCK_POLL_SECONDS)
    finally:
        probe.unlink()


def journal_state_fixture(home):
    original = home / 'delegate-executions' / 'unit'
    original.mkdir(parents=True)
    (original / 'leaf').write_text('old')
    journal = home_reclaim_intent_journal.ReclaimIntentJournal(home, datetime.now(timezone.utc), home_reclaim.HomeReclaimRefusal)
    policy = home_reclaim._resolved_reclaim_policy(home)
    old = (journal.now - timedelta(days=policy['ephemeral']['delegate_executions']['max_age_days']) - timedelta.resolution).timestamp()
    for item in (original / 'leaf', original):
        os.utime(item, (old, old))
    from spendguard.platform.home_reclaim_capture_gate import capture_reclaim_eligibility
    wait_for_filesystem_clock_past_tree(home, original)
    journal.capture_evidence = capture_reclaim_eligibility(original, 'delegate_executions', policy, journal.now, home)
    pending = journal.pending_path(original)
    journal.record_reclaim_intent(original, pending, 'delegate_executions')
    original.rename(pending)
    return original, pending, journal


def journal_state_rewrite_proof():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        original, pending, journal = journal_state_fixture(home)
        leaf = pending / 'leaf'
        timestamp = leaf.stat().st_mtime_ns
        journal_state_wait_for_tick(home, journal.entries[0]['rename_time_ns'])
        leaf.write_text('changed')
        os.utime(leaf, ns=(timestamp, timestamp))
        with patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value=set()):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
        assert (original / 'leaf').stat().st_ctime_ns > journal.entries[0]['rename_time_ns']
        assert (original / 'leaf').read_text() == 'changed', report
        assert any('changed after the eligibility check' in item['reason'] for item in report['refusals']), report
        assert report['categories']['delegate_executions']['deleted'] == 0, report


def journal_state_partial_proof():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        original = home / 'delegate-executions' / 'unit'
        original.mkdir(parents=True)
        (original / 'leaf').write_text('first')
        (original / 'second').write_text('second')
        (original / 'state.json').write_text('{"state": "success"}')
        journal = home_reclaim_intent_journal.ReclaimIntentJournal(home, datetime.now(timezone.utc), home_reclaim.HomeReclaimRefusal)
        from spendguard.platform.home_reclaim_capture_gate import capture_reclaim_eligibility
        policy = home_reclaim._resolved_reclaim_policy(home)
        wait_for_filesystem_clock_past_tree(home, original)
        journal.capture_evidence = capture_reclaim_eligibility(original, 'delegate_executions', {'ephemeral': {}}, journal.now)
        journal.capture_gate_context = (home, policy, journal.now, home_reclaim.HomeReclaimRefusal)
        real_unlink = os.unlink
        def interrupt_after_first_unlink(*args, **kwargs):
            real_unlink(*args, **kwargs)
            raise OSError('interrupted after unlink')
        with patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value=set()), \
             patch('spendguard.platform.home_reclaim_handle_walk.os.unlink', side_effect=interrupt_after_first_unlink):
            _, error, _ = delete_reclaim_candidate('delegate_executions', original, journal, home_reclaim.RECLAIM_LSOF_EXECUTABLE_DEFAULT)
        assert error is not None
        pending = Path(journal.entries[0]['pending'])
        assert len(list(pending.iterdir())) == 2
        with patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value=set()):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
        assert not pending.exists(), report


def journal_state_blocked_proof():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        original, pending, journal = journal_state_fixture(home)
        original.mkdir()
        (original / 'user').write_text('safe')
        with patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value={pending}):
            try:
                delete_reclaim_candidate('delegate_executions', pending, journal, home_reclaim.RECLAIM_LSOF_EXECUTABLE_DEFAULT)
            except Exception as error:
                message = str(error)
            else:
                raise AssertionError('expected blocked restore')
        assert original.joinpath('user').read_text() == 'safe' and pending.joinpath('leaf').read_text() == 'old'
        assert str(original) in message and str(pending) in message and 'restore blocked' in message, message
        assert journal.entries[0]['state'] == 'RESTORE-BLOCKED'
        with patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value={pending}):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
            assert report['restore_blocked'] == 1, report
            assert home_reclaim.run_home_reclaim_cli(home=str(home), apply=True) != 0
        original.joinpath('user').unlink()
        original.rmdir()
        independent = home / 'distribution-wheels' / 'candidate'
        independent.parent.mkdir()
        independent.write_text('discard')
        wait_for_filesystem_clock_past_tree(home, independent)
        with patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value={pending}):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
        assert original.joinpath('leaf').read_text() == 'old' and not pending.exists(), report
        assert any(item['path'] == str(original) and 'restored' in item['reason'] for item in report['refusals']), report
        assert not independent.exists(), report


def journal_state_restore_race_proof():
    from spendguard.platform.home_reclaim_allocation_ownership import reclaim_verify_detached_open_paths
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        original, pending, journal = journal_state_fixture(home)
        from spendguard.platform import home_reclaim_exclusive_rename as exclusive
        real_rename = exclusive.reclaim_rename_without_replacement
        def recreate_before_restore(path, destination):
            original.mkdir()
            (original / 'user').write_text('safe')
            return real_rename(path, destination)
        with patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value={pending}), \
             patch.object(exclusive, 'reclaim_rename_without_replacement', recreate_before_restore):
            try:
                reclaim_verify_detached_open_paths(pending, journal, home_reclaim.RECLAIM_LSOF_EXECUTABLE_DEFAULT)
            except Exception as error:
                message = str(error)
            else:
                raise AssertionError('restore unexpectedly succeeded')
        assert (original / 'user').read_text() == 'safe'
        assert (pending / 'leaf').read_text() == 'old'
        assert str(original) in message and str(pending) in message and 'restore blocked' in message
        assert journal.entries[0]['state'] == 'RESTORE-BLOCKED'


def main():
    failures = []
    for case in (journal_state_rewrite_proof, journal_state_partial_proof, journal_state_blocked_proof, journal_state_restore_race_proof):
        try:
            case()
        except Exception as error:
            failures.append(f'{case.__name__}: {type(error).__name__}: {error}')
    assert not failures, '\n'.join(failures)
    print('OK test_home_reclaim_journal_states')


if __name__ == '__main__':
    main()
