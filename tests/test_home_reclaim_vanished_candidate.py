"""Prove only an original candidate disappearing is a successful outcome."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-reclaim-vanished-')

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import sys

from _filesystem_clock_tick import wait_for_filesystem_clock_past_tree
from spendguard.platform import home_reclaim, home_reclaim_allocation_ownership as ownership
from spendguard.platform import home_reclaim_confirmation, home_reclaim_capture_gate
from spendguard.platform.home_reclaim_intent_journal import ReclaimIntentJournal

STAT_BLOCK_BYTES = 512


def proof_reclaim_vanished_candidate(stage):
    with TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        root = home / home_reclaim.RECLAIM_DEFAULT_CACHE_DIRECTORIES['distribution_wheels']['dirname']
        root.mkdir()
        candidate = root / 'candidate'
        other = root / 'other'
        candidate.write_bytes(b'candidate')
        other.write_bytes(b'other')
        other_allocation = other.stat().st_blocks * STAT_BLOCK_BYTES
        wait_for_filesystem_clock_past_tree(home, candidate, other)
        original_intent = ReclaimIntentJournal.record_reclaim_intent
        original_confirm = home_reclaim_confirmation.reclaim_confirm_detached
        original_capture = home_reclaim_capture_gate.capture_reclaim_eligibility

        def remove_before_intent(journal, path, pending, category=None):
            if path == candidate and stage == 'intent':
                path.unlink()
            result = original_intent(journal, path, pending, category)
            if path == candidate and stage == 'rename':
                path.unlink()
            return result

        def remove_before_capture(path, *args):
            if path == candidate and stage == 'capture':
                path.unlink()
            return original_capture(path, *args)

        def remove_after_capture(pending, original, journal, context):
            if original == candidate and stage == 'pending':
                pending.unlink()
            return original_confirm(pending, original, journal, context)

        now = datetime.now(timezone.utc) + timedelta(days=1)
        with patch.object(ownership, 'capture_reclaim_open_paths', return_value={home}), \
             patch.object(ReclaimIntentJournal, 'record_reclaim_intent', remove_before_intent), \
             patch.object(home_reclaim_capture_gate, 'capture_reclaim_eligibility', remove_before_capture), \
             patch.object(home_reclaim_confirmation, 'reclaim_confirm_detached', remove_after_capture):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True, now_utc=now.isoformat())
        assert not other.exists(), report
        output, errors = StringIO(), StringIO()
        with patch.object(home_reclaim, 'reclaim_home_artifacts', return_value=report), \
             redirect_stdout(output), redirect_stderr(errors):
            status = home_reclaim.run_home_reclaim_cli(apply=True)
        if stage != 'pending':
            assert not report['failures'], report
            assert report['already_removed'] == [{'path': str(candidate), 'reason': 'already removed by its owner'}], report
            assert report['categories']['distribution_wheels']['deleted'] == 1, report
            assert report['already_removed_count'] == 1, report
            assert report['allocated_bytes_of_removed_files'] == other_allocation, report
            assert status == 0 and str(candidate) in output.getvalue(), (status, output.getvalue())
            json_output = StringIO()
            with patch.object(home_reclaim, 'reclaim_home_artifacts', return_value=report), redirect_stdout(json_output):
                assert home_reclaim.run_home_reclaim_cli(apply=True, json_output=True) == 0
            assert json.loads(json_output.getvalue())['already_removed'] == report['already_removed']
        else:
            assert report['failures'] or any(item['could_not_evaluate'] for item in report['categories'].values()), report
            assert status != 0, report


if __name__ == '__main__':
    for scenario in (sys.argv[1:] or ('capture', 'intent', 'rename', 'pending')):
        proof_reclaim_vanished_candidate(scenario)
    print('OK vanished candidate boundaries')
