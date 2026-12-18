"""Regressions for retained worktree ownership and allocated-byte reporting."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-home-reclaim-retained-and-allocated-")

import json
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from unittest.mock import patch
from types import SimpleNamespace

from spendguard.platform import home_reclaim
from spendguard.manage.token_operations import DELEGATE_WORKTREE_METADATA_FILENAME

RECLAIM_PROOF_CLOCK = datetime.now(timezone.utc)
RECLAIM_PROOF_OLD = (RECLAIM_PROOF_CLOCK - timedelta(days=90)).timestamp()
RECLAIM_PROOF_BLOCK_BYTES = 512
RECLAIM_PROOF_SPARSE_OFFSET = 64 * 1024 * 1024


def reclaim_proof_confirmed_journal(path):
    return SimpleNamespace(entries=[{'pending': str(path), 'confirmed': True}])


def age_reclaim_proof_tree(path):
    for item in [path, *path.rglob('*')]:
        os.utime(item, (RECLAIM_PROOF_OLD, RECLAIM_PROOF_OLD), follow_symlinks=False)


def proof_retained_worktree_preserves_execution():
    with tempfile.TemporaryDirectory() as temp:
        home = Path(temp).resolve()
        execution = home / 'delegate-executions' / 'owned'
        execution.mkdir(parents=True)
        (execution / 'state.json').write_text(json.dumps({'state': 'success'}))
        worktree = home / 'delegate-worktrees' / 'owned'
        worktree.mkdir(parents=True)
        (execution / DELEGATE_WORKTREE_METADATA_FILENAME).write_text(json.dumps({'path': str(worktree), 'retained': True}))
        age_reclaim_proof_tree(execution)
        age_reclaim_proof_tree(worktree)
        with patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value=set()):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True, now_utc=RECLAIM_PROOF_CLOCK.isoformat())
        assert execution.exists() and worktree.exists(), report
        assert any(x['path'] == str(execution) and 'its worktree is retained' in x['reason'] for x in report['refusals']), report


def proof_allocated_bytes_exclude_surviving_hardlink():
    with tempfile.TemporaryDirectory() as temp:
        home = Path(temp).resolve()
        candidate = home / 'distribution-wheels'
        candidate.mkdir()
        sparse = candidate / 'sparse.whl'
        with sparse.open('wb') as stream:
            stream.seek(RECLAIM_PROOF_SPARSE_OFFSET)
            stream.write(b'x')
        linked = candidate / 'linked.whl'
        linked.write_bytes(b'linked')
        os.link(linked, home / 'surviving-link')
        expected = sparse.stat().st_blocks * RECLAIM_PROOF_BLOCK_BYTES
        with patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value=set()):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True, now_utc=RECLAIM_PROOF_CLOCK.isoformat())
        assert report['allocated_bytes_of_removed_files'] == expected, (expected, report)
        assert 'freed_bytes' not in json.dumps(report)
        assert 'filesystem_free_space_change_bytes' in report, report
        assert (home / 'surviving-link').read_bytes() == b'linked'



def proof_partial_reclaim_reports_removed_blocks():
    with tempfile.TemporaryDirectory() as temp:
        home = Path(temp).resolve()
        candidate = home / 'delegate-executions' / 'partial'
        candidate.mkdir(parents=True)
        (candidate / 'state.json').write_text(json.dumps({'state': 'success'}))
        removed = candidate / 'removed'
        removed.write_bytes(b'removed')
        expected = sum(item.stat().st_blocks * RECLAIM_PROOF_BLOCK_BYTES for item in candidate.iterdir())
        age_reclaim_proof_tree(candidate)

        with patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value=set()), \
                patch('os.rmdir', side_effect=OSError('injected partial deletion')):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True, now_utc=RECLAIM_PROOF_CLOCK.isoformat())
        assert report['freed_bytes'] == expected, (expected, report)
        assert report['failures'], report


def main():
    proof_retained_worktree_preserves_execution()
    proof_allocated_bytes_exclude_surviving_hardlink()
    proof_partial_reclaim_reports_removed_blocks()
    print('OK retained worktree and allocated byte proofs')


def proof_public_home_refuses_every_candidate():
    import stat
    with tempfile.TemporaryDirectory() as temp:
        home = Path(temp).resolve()
        wheel = home / 'distribution-wheels' / 'candidate'
        wheel.parent.mkdir()
        wheel.write_bytes(b'preserve')
        log = home / 'lane_queue_archive.jsonl.1'
        log.write_bytes(b'preserve')
        home.chmod(stat.S_IRWXU | stat.S_IXGRP)
        original_stat = Path.stat
        def public_path_stat(path, *args, **kwargs):
            info = original_stat(path, *args, **kwargs)
            values = list(info)
            values[stat.ST_MODE] |= stat.S_IXGRP | stat.S_IXOTH
            return os.stat_result(values)
        with patch.object(Path, 'stat', public_path_stat), \
                patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value=set()):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
        assert wheel.exists() and log.exists(), report
        for category in ('distribution_wheels',):
            assert report['categories'][category]['could_not_evaluate'] == 1, report
        assert report['categories']['rotated_logs']['count'] == 0, report
        assert all('home is accessible to other users' in item['reason'] for item in report['refusals']), report


def proof_private_home_accepts_public_delegate_root():
    import stat
    with tempfile.TemporaryDirectory() as temp:
        home = Path(temp).resolve()
        root = home / 'delegate-executions'
        root.mkdir(mode=stat.S_IRWXU | stat.S_IXOTH)
        root.chmod(stat.S_IRWXU | stat.S_IXOTH)
        wheel = home / 'distribution-wheels' / 'candidate'
        wheel.parent.mkdir()
        wheel.write_bytes(b'preserve')
        with patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value=set()):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
        assert not wheel.exists() and report['categories']['distribution_wheels']['deleted'] == 1, report


def proof_late_hardlink_is_not_credited():
    from spendguard.platform import home_reclaim_processing
    with tempfile.TemporaryDirectory() as temp:
        home = Path(temp).resolve()
        wheel = home / 'distribution-wheels' / 'candidate'
        wheel.parent.mkdir()
        wheel.write_bytes(b'preserve')
        original_delete = home_reclaim_processing.delete_reclaim_candidate
        def link_before_reclaim_unlink(category, path, journal, executable):
            os.link(path, home / 'external-link')
            return original_delete(category, path, journal, executable)
        with patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value=set()), \
                patch.object(home_reclaim_processing, 'delete_reclaim_candidate', side_effect=link_before_reclaim_unlink):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
        assert report['freed_bytes'] == 0, report
        assert (home / 'external-link').read_bytes() == b'preserve'


def proof_unlink_mixed_tree_allocations():
    from spendguard.platform.home_reclaim_allocation_ownership import reclaim_unlink_pending_tree
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        tree = root / 'candidate'
        tree.mkdir()
        sparse = tree / 'sparse'
        with sparse.open('wb') as stream:
            stream.seek(RECLAIM_PROOF_SPARSE_OFFSET)
            stream.write(b'x')
        linked = tree / 'linked'
        linked.write_bytes(b'linked')
        os.link(linked, root / 'surviving')
        internal = tree / 'internal'
        internal.write_bytes(b'internal')
        os.link(internal, tree / 'second')
        target = root / 'target'
        target.write_bytes(b'target')
        (tree / 'external-symlink').symlink_to(target)
        expected = sum(item.stat().st_blocks * RECLAIM_PROOF_BLOCK_BYTES for item in (sparse, internal))
        assert sparse.stat().st_size > sparse.stat().st_blocks * RECLAIM_PROOF_BLOCK_BYTES
        credited, error = reclaim_unlink_pending_tree(tree, reclaim_proof_confirmed_journal(tree))
        assert error is None and credited == expected, (credited, expected, error)
        assert target.read_bytes() == b'target' and (root / 'surviving').read_bytes() == b'linked'


def proof_reclaim_discrepancy_notice():
    from collections import namedtuple
    from io import StringIO
    from contextlib import redirect_stdout
    usage = namedtuple('ReclaimProofUsage', 'total used free')
    with tempfile.TemporaryDirectory() as temp:
        home = Path(temp).resolve()
        with patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value=set()), \
             patch('spendguard.platform.home_reclaim_processing.shutil.disk_usage', side_effect=[usage(10, 5, 5), usage(10, 4, 6)]), \
             redirect_stdout(StringIO()) as output:
            status = home_reclaim.run_home_reclaim_cli(home=str(home), apply=True)
        assert status == 0 and 'differ beyond the configured tolerance' in output.getvalue()


def proof_reclaim_prune_failure_keeps_credit():
    import subprocess
    from spendguard.platform.home_reclaim_intent_journal import ReclaimIntentJournal
    from spendguard.platform.home_reclaim_processing import delete_reclaim_candidate
    from spendguard.platform.home_reclaim_capture_gate import capture_reclaim_eligibility
    with tempfile.TemporaryDirectory() as temp:
        home = Path(temp).resolve()
        repository = home / 'repository'
        repository.mkdir()
        def git(*args):
            return subprocess.run(['git', '-C', str(repository), *args], check=True, capture_output=True)
        git('init')
        (repository / 'tracked').write_bytes(b'tracked')
        git('add', 'tracked')
        git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@invalid', 'commit', '-m', 'fixture')
        worktree = home / 'worktree'
        git('worktree', 'add', '--detach', str(worktree))
        expected = sum(item.lstat().st_blocks * RECLAIM_PROOF_BLOCK_BYTES for item in worktree.iterdir())
        journal = ReclaimIntentJournal(home, RECLAIM_PROOF_CLOCK, home_reclaim.HomeReclaimRefusal)
        journal.capture_evidence = capture_reclaim_eligibility(worktree, 'delegate_worktrees', {'ephemeral': {}}, RECLAIM_PROOF_CLOCK)
        journal.capture_gate_context = (home, {}, RECLAIM_PROOF_CLOCK, home_reclaim.HomeReclaimRefusal)
        with patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value=set()), \
             patch('spendguard.platform.home_reclaim_capture_gate.verify_reclaim_capture', return_value=None), \
             patch('spendguard.platform.home_reclaim_registration.reclaim_remove_registration', side_effect=OSError('cleanup failed')):
            credited, error, pruned = delete_reclaim_candidate('delegate_worktrees', worktree, journal, 'fixture')
        assert credited == expected and str(error) == 'registration left in place: cleanup failed' and not pruned and not worktree.exists()




def proof_reclaim_handle_replacement_refused():
    from spendguard.platform.home_reclaim_allocation_ownership import reclaim_unlink_pending_tree
    with tempfile.TemporaryDirectory() as temp:
        base = Path(temp)
        tree = base / 'tree'
        child = tree / 'child'
        child.mkdir(parents=True)
        (child / 'payload').write_text('inside')
        outside = base / 'outside'
        outside.mkdir()
        target = outside / 'payload'
        target.write_text('outside')
        original_stat = os.stat
        swapped = False
        def replace_after_enumeration(path, *args, **kwargs):
            nonlocal swapped
            info = original_stat(path, *args, **kwargs)
            if not swapped and path == 'child' and kwargs.get('dir_fd') is not None:
                swapped = True
                child.rename(base / 'detached')
                child.symlink_to(outside, target_is_directory=True)
            return info
        with patch('os.stat', side_effect=replace_after_enumeration):
            _, error = reclaim_unlink_pending_tree(tree, reclaim_proof_confirmed_journal(tree))
        assert swapped and error is not None and target.read_text() == 'outside'


def proof_reclaim_foreign_device_refused():
    from spendguard.platform.home_reclaim_allocation_ownership import reclaim_unlink_pending_tree
    with tempfile.TemporaryDirectory() as temp:
        home = Path(temp)
        tree = home / 'distribution-wheels' / 'tree'
        child = tree / 'child'
        child.mkdir(parents=True)
        target = child / 'payload'
        target.write_text('outside filesystem')
        original_stat = os.stat
        def foreign_device_stat(path, *args, **kwargs):
            info = original_stat(path, *args, **kwargs)
            if path == 'child' and kwargs.get('dir_fd') is not None:
                values = list(info)
                values[stat.ST_DEV] = info.st_dev + 1
                return os.stat_result(values)
            return info
        with patch('os.stat', side_effect=foreign_device_stat):
            _, error = reclaim_unlink_pending_tree(tree, reclaim_proof_confirmed_journal(tree))
        assert error is not None and 'contains another filesystem' in str(error) and target.exists()
        with patch('os.stat', side_effect=foreign_device_stat):
            try:
                home_reclaim._contained_tree_size(tree, home, home_reclaim.RECLAIM_DEFAULT_PROTECTION)
            except home_reclaim.HomeReclaimRefusal as refusal:
                assert str(refusal) == 'contains another filesystem' and target.exists()
            else:
                raise AssertionError('eligibility accepted another filesystem')
        with patch('os.stat', side_effect=foreign_device_stat), \
                patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value=set()):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
        assert any(item['reason'] == 'contains another filesystem' for item in report['refusals'])
        assert target.exists()


def proof_reclaim_replacement_reported():
    from spendguard.platform import home_reclaim_allocation_ownership as ownership
    from spendguard.platform import home_reclaim_processing as processing
    with tempfile.TemporaryDirectory() as temp:
        home = Path(temp)
        candidate = home / 'distribution-wheels' / 'candidate'
        child = candidate / 'child'
        child.mkdir(parents=True)
        (child / 'payload').write_text('inside')
        outside = home / 'outside'
        outside.mkdir()
        target = outside / 'payload'
        target.write_text('outside')
        original_stat = os.stat
        original_remove = ownership.reclaim_unlink_pending_tree
        def remove_with_replacement(pending, journal):
            def replace_child(path, *args, **kwargs):
                info = original_stat(path, *args, **kwargs)
                if path == 'child' and kwargs.get('dir_fd') is not None:
                    (pending / 'child').rename(home / 'detached')
                    (pending / 'child').symlink_to(outside, target_is_directory=True)
                return info
            with patch('os.stat', side_effect=replace_child):
                return original_remove(pending, journal)
        with patch.object(ownership, 'capture_reclaim_open_paths', return_value=set()), \
                patch.object(processing, 'reclaim_unlink_pending_tree', side_effect=remove_with_replacement):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
        assert report['failures'] and target.read_text() == 'outside', report


def proof_reclaim_unavailable_handles_fail_closed():
    from spendguard.platform import home_reclaim_handle_walk as walker
    from spendguard.platform.home_reclaim_allocation_ownership import reclaim_unlink_pending_tree
    with tempfile.TemporaryDirectory() as temp:
        tree = Path(temp) / 'tree'
        tree.mkdir()
        target = tree / 'payload'
        target.write_text('preserve')
        journal = reclaim_proof_confirmed_journal(tree)
        with patch.object(walker, 'RECLAIM_HANDLE_OPERATIONS_AVAILABLE', False):
            credited, error = reclaim_unlink_pending_tree(tree, journal)
        assert credited == 0 and str(error) == walker.RECLAIM_HANDLE_UNAVAILABLE and target.exists()


if __name__ == '__main__':
    proof_reclaim_unavailable_handles_fail_closed()
    proof_reclaim_replacement_reported()
    proof_reclaim_handle_replacement_refused()
    proof_reclaim_foreign_device_refused()
    proof_public_home_refuses_every_candidate()
    proof_private_home_accepts_public_delegate_root()
    proof_late_hardlink_is_not_credited()
    proof_unlink_mixed_tree_allocations()
    proof_reclaim_discrepancy_notice()
    proof_reclaim_prune_failure_keeps_credit()
    main()
