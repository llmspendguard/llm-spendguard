"""Prove the detached object is rechecked before any deletion."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from spendguard.platform import home_reclaim, home_reclaim_allocation_ownership as ownership
from spendguard.platform.home_reclaim_intent_journal import ReclaimIntentJournal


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
    for scenario in ('identity', 'added', 'file', 'ordinary'):
        proof_reclaim_capture_races(scenario)
    print('OK s1-1 s1-2 s1-3 s1-5')
