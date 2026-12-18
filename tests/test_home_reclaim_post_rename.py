"""Prove post-rename open evidence restores independent reclaim candidates."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-home-reclaim-post-rename-")

import os
from pathlib import Path
import tempfile
import time
from unittest.mock import patch

from spendguard.platform import home_reclaim, home_reclaim_allocation_ownership as ownership
from spendguard.platform import home_reclaim_intent_journal
from spendguard.platform.home_reclaim_references import ReclaimReferenceUnknown

POST_RENAME_CLOCK_POLL_SECONDS = 0.01
POST_RENAME_CLOCK_MARGIN_TICKS = 2


def reclaim_post_rename_target(paths, candidate):
    return next((path for path in paths if path.name.endswith('-' + candidate.name)
                 and (path / 'payload').exists()), None)


def reclaim_post_rename_wait_for_tick(home, *paths):
    """Separate fixture changes from capture on coarse filesystem clocks."""
    latest_change = max(path.stat().st_ctime_ns for path in paths)
    probe = home / 'clock-probe'
    observed = 0
    try:
        while True:
            probe.write_text(str(time.time_ns()))
            timestamp = probe.stat().st_ctime_ns
            if timestamp > latest_change:
                latest_change = timestamp
                observed += 1
                if observed == POST_RENAME_CLOCK_MARGIN_TICKS:
                    break
            time.sleep(POST_RENAME_CLOCK_POLL_SECONDS)
    finally:
        probe.unlink()


def proof_reclaim_post_rename(mode):
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        root = home / home_reclaim.RECLAIM_DEFAULT_CACHE_DIRECTORIES['distribution_wheels']['dirname']
        candidate = root / 'candidate'
        candidate.mkdir(parents=True)
        leaf = candidate / 'payload'
        payload = b'unchanged evidence'
        leaf.write_bytes(payload)
        other = root / 'other'
        other.mkdir()
        (other / 'payload').write_bytes(payload)
        # Directory enumeration can return the other pending unit first.
        other_pending = root / ('.reclaim-pending-fixture-' + other.name)
        candidate_pending = root / ('.reclaim-pending-fixture-' + candidate.name)
        other.rename(other_pending)
        candidate.rename(candidate_pending)
        # The former first-match selection chooses the wrong unit in this order.
        assert next(path for path in [other_pending, candidate_pending]
                    if path.name.startswith('.reclaim-pending-') and (path / 'payload').exists()) == other_pending
        assert reclaim_post_rename_target([other_pending, candidate_pending], candidate) == candidate_pending
        other_pending.rename(other)
        candidate_pending.rename(candidate)
        # The children must predate capture by at least one filesystem clock tick.
        reclaim_post_rename_wait_for_tick(home, leaf, other / 'payload')
        held = []
        calls = []
        def listing(_executable, **kwargs):
            calls.append(True)
            if len(calls) == 1:
                return {home}
            pending = reclaim_post_rename_target(root.iterdir(), candidate)
            if pending is not None and (pending / 'payload').read_bytes() == payload and not held:
                if mode == 'unavailable':
                    held.append(None)
                    return ReclaimReferenceUnknown('listing unavailable')
                held.append((pending / 'payload').open('rb'))
                info = os.fstat(held[0].fileno())
                return {home, (info.st_dev, info.st_ino)}
            return {home}
        with patch.object(ownership, 'capture_reclaim_open_paths', side_effect=listing):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
        assert candidate.exists() and leaf.read_bytes() == payload, report
        assert not other.exists(), report
        summary = report['categories']['distribution_wheels']
        assert summary['refused_bytes'] >= len(payload), report
        if mode == 'unavailable':
            assert summary['could_not_evaluate'] == 1, report
        else:
            assert any('open file within candidate' in row['reason'] for row in report['refusals']), report
            held[0].close()
            with patch.object(ownership, 'capture_reclaim_open_paths', return_value={home}):
                later = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
            assert not candidate.exists(), later


def proof_reclaim_restore_failure_preserves_intent():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        root = home / home_reclaim.RECLAIM_DEFAULT_CACHE_DIRECTORIES['distribution_wheels']['dirname']
        candidate = root / 'candidate'
        candidate.mkdir(parents=True)
        (candidate / 'payload').write_bytes(b'evidence')
        reclaim_post_rename_wait_for_tick(home, candidate / 'payload')
        from spendguard.platform import home_reclaim_exclusive_rename as exclusive
        original_rename = exclusive.reclaim_rename_without_replacement
        calls = []
        def deny_reclaim_restore(path, target):
            if target == candidate:
                raise PermissionError('restore denied')
            return original_rename(path, target)
        def unavailable_after_detach(_executable, **kwargs):
            calls.append(True)
            return {home} if len(calls) == 1 else ReclaimReferenceUnknown('listing unavailable')
        with patch.object(ownership, 'capture_reclaim_open_paths', side_effect=unavailable_after_detach), \
             patch.object(exclusive, 'reclaim_rename_without_replacement', deny_reclaim_restore):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
        assert any('restore denied' in item['reason'] for item in report['refusals']), report
        import json
        entries = json.loads((home / home_reclaim_intent_journal.RECLAIM_JOURNAL_FILENAME).read_text())
        assert len(entries) == 1 and (Path(entries[0]['pending']) / 'payload').read_bytes() == b'evidence'
        with patch.object(ownership, 'capture_reclaim_open_paths', return_value={home}):
            resumed = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
        assert not Path(entries[0]['pending']).exists() and (candidate / 'payload').exists(), resumed


def main():
    for mode in ('held', 'unavailable'):
        proof_reclaim_post_rename(mode)
    proof_reclaim_restore_failure_preserves_intent()
    print('OK O4-1 O4-3 O4-4 O4-5')


if __name__ == '__main__':
    main()
