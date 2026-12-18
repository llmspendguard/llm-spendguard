"""Prove the detached object is rechecked before any deletion."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-home-reclaim-capture-gate-")

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from _filesystem_clock_tick import wait_for_filesystem_clock_past_tree

from spendguard.platform import home_reclaim, home_reclaim_allocation_ownership as ownership
from spendguard.platform.home_reclaim_intent_journal import ReclaimIntentJournal
from spendguard.platform.home_reclaim_capture_gate import capture_reclaim_eligibility, reclaim_capture_tree_changed

CAPTURE_FIXTURE_RETENTION_DAYS = 30
CAPTURE_FIXTURE_AGE_DAYS = 3 * CAPTURE_FIXTURE_RETENTION_DAYS


def proof_reclaim_capture_separates_age_and_change():
    with TemporaryDirectory() as directory:
        candidate = Path(directory) / 'candidate'
        candidate.mkdir()
        leaf = candidate / 'leaf'
        leaf.write_text('old')
        now = datetime.now(timezone.utc)
        old = (now - timedelta(days=CAPTURE_FIXTURE_AGE_DAYS)).timestamp()
        os.utime(leaf, (old, old))
        os.utime(candidate, (old, old))
        policy = {'ephemeral': {'fixture': {'max_age_days': CAPTURE_FIXTURE_RETENTION_DAYS}}}
        wait_for_filesystem_clock_past_tree(candidate.parent, candidate)
        capture = capture_reclaim_eligibility(candidate, 'fixture', policy, now)
        assert not reclaim_capture_tree_changed(candidate, capture)
        leaf.write_text('new')
        os.utime(leaf, (old, old))
        assert reclaim_capture_tree_changed(candidate, capture)


def proof_reclaim_capture_races(mode):
    with TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        parent = home / home_reclaim.RECLAIM_DEFAULT_CACHE_DIRECTORIES['distribution_wheels']['dirname']
        parent.mkdir()
        candidate = parent / 'candidate'
        if mode == 'file':
            candidate.write_bytes(b'old')
        else:
            candidate.mkdir()
            (candidate / 'old').write_bytes(b'old')
        now = datetime.now(timezone.utc) + timedelta(days=1)
        original = ReclaimIntentJournal.record_reclaim_intent
        def mutate_before_reclaim_rename(journal, path, pending, category=None):
            if mode == 'identity':
                path.rename(parent / 'moved')
                path.mkdir()
                (path / 'new').write_bytes(b'new')
            elif mode == 'added':
                (path / 'new').write_bytes(b'new')
            elif mode == 'file':
                path.write_bytes(b'changed size')
            return original(journal, path, pending, category)
        # The cutoff is fixed before the mutation, and newly written entries must be later.
        now = datetime.now(timezone.utc) if mode != 'ordinary' else now
        wait_for_filesystem_clock_past_tree(home, candidate)
        with patch.object(ownership, 'capture_reclaim_open_paths', return_value={home}), \
             patch.object(ReclaimIntentJournal, 'record_reclaim_intent', mutate_before_reclaim_rename):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True, now_utc=now.isoformat())
        if mode == 'ordinary':
            assert not candidate.exists(), report
        else:
            assert candidate.exists(), report
            expected = 'different item' if mode == 'identity' else 'changed after the eligibility check'
            assert any(expected in item['reason'] for item in report['refusals']), report


if __name__ == '__main__':
    proof_reclaim_capture_separates_age_and_change()
    for scenario in ('identity', 'added', 'file', 'ordinary'):
        proof_reclaim_capture_races(scenario)
    print('OK s1-1 s1-2 s1-3 s1-5')
