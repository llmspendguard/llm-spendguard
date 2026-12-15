"""Exercise owner identifiers and snapshot rank after reclaim detaches an item."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-home-reclaim-identifier-proof-")

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from unittest.mock import patch

from spendguard.platform import home_reclaim, home_reclaim_allocation_ownership as ownership
from spendguard.platform.home_reclaim_references import _reclaim_owner_locations


def proof_reclaim_identifier_races(scenario):
    with TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        future = datetime.now(timezone.utc) + timedelta(days=30)
        database, journal = _reclaim_owner_locations(home)
        journal.mkdir()
        execution = journal / 'job'
        execution.mkdir()
        (execution / 'state.json').write_text(json.dumps({'state': 'success'}))
        with sqlite3.connect(database) as connection:
            connection.execute('CREATE TABLE delegate_jobs (execution_id TEXT, state TEXT)')
            connection.execute('INSERT INTO delegate_jobs VALUES (?, ?)', ('job', 'done'))
        candidate = execution
        admin = None
        if scenario == 'worktree':
            repo = home / 'repo'
            repo.mkdir()
            def git(*args):
                return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True).stdout
            git('init')
            (repo / 'tracked').write_text('fixture')
            git('add', 'tracked')
            git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@invalid', 'commit', '-m', 'fixture')
            candidate = home / 'delegate-worktrees' / 'worktree'
            candidate.parent.mkdir()
            git('worktree', 'add', '--detach', str(candidate))
            admin = Path((candidate / '.git').read_text().strip().removeprefix('gitdir: '))
            (execution / 'worktree.json').write_text(json.dumps({'path': str(candidate), 'retained': False}))
        if scenario == 'snapshot':
            candidate = home / 'fixture_state.20200101T000000Z.save.json'
            newer = home / 'fixture_state.20210101T000000Z.save.json'
            candidate.write_text('old')
            newer.write_text('new')
        if scenario == 'link':
            other = home / 'other-execution'
            other.mkdir()
            (other / 'state.json').write_text(json.dumps({'state': 'running'}))
        original_rename = Path.rename
        def change_after_reclaim_rename(path, target):
            if path == candidate and scenario == 'unsettled':
                with sqlite3.connect(database) as connection:
                    connection.execute('UPDATE delegate_jobs SET state = ? WHERE execution_id = ?', ('running', 'job'))
            result = original_rename(path, target)
            if path == candidate:
                if scenario == 'link':
                    with sqlite3.connect(database) as connection:
                        connection.execute('UPDATE delegate_jobs SET state = ? WHERE execution_id = ?', ('running', 'job'))
                    path.symlink_to(other, target_is_directory=True)
                elif scenario == 'snapshot':
                    newer.unlink()
            return result
        with patch.object(ownership, 'capture_reclaim_open_paths', return_value={home}), \
             patch.object(Path, 'rename', change_after_reclaim_rename):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True, now_utc=future.isoformat())
        if scenario in ('unsettled', 'snapshot'):
            assert candidate.exists(), report
            assert report['refusals'], report
        elif scenario == 'link':
            assert candidate.is_symlink() and list(journal.glob('.reclaim-pending-*')), report
            assert other.exists() and any('restore blocked' in row['reason'] for row in report['refusals']), report
        else:
            assert not candidate.exists(), report
            if admin is not None:
                assert not admin.exists(), report
                assert str(candidate) in report['registrations_pruned'], report


if __name__ == '__main__':
    failures = []
    for case in ('execution', 'worktree', 'unsettled', 'link', 'snapshot'):
        try:
            proof_reclaim_identifier_races(case)
            print(f'PASS {case}')
        except AssertionError as error:
            failures.append(case)
            print(f'FAIL {case}: {error}')
    assert not failures, failures
    print('OK s1-5e s1-5w u1-1 u1-2 u1-3')
