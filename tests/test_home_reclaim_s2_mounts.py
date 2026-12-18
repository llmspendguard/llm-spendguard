"""A mount-table refusal precedes any candidate walk."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-home-reclaim-s2-mounts-")

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from spendguard.platform import home_reclaim, home_reclaim_allocation_ownership as ownership
from spendguard.platform import home_reclaim_handle_walk as walk
from spendguard.platform import home_reclaim_mount_snapshot as mounts
from spendguard.platform.home_reclaim_references import ReclaimReferenceUnknown


def proof_reclaim_s2_mount_filter(snapshot):
    with TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        candidate = home / 'distribution-wheels' / 'item'
        candidate.mkdir(parents=True)
        mount = candidate / 'mounted'
        mount.mkdir()
        evidence = {mount} if snapshot == 'mount' else ReclaimReferenceUnknown('could not evaluate mount table')
        with patch.object(mounts, 'capture_reclaim_mount_points', return_value=evidence, create=True), \
             patch.object(walk, 'reclaim_handle_tree', side_effect=AssertionError('candidate was walked')), \
             patch.object(ownership, 'capture_reclaim_open_paths', return_value=set()):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
        assert candidate.exists()
        if snapshot == 'mount':
            assert any('contains another filesystem' in row['reason'] for row in report['refusals'])
        else:
            assert report['categories']['distribution_wheels']['could_not_evaluate']


if __name__ == '__main__':
    proof_reclaim_s2_mount_filter('mount')
    proof_reclaim_s2_mount_filter('unreadable')
    print('OK proof_reclaim_s2_mount_filter')
