"""Execution record compaction survives interrupted unlink without dropping evidence."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-execution-compaction-")

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from unittest.mock import patch

from _filesystem_clock_tick import wait_for_filesystem_clock_past_tree
from spendguard.manage.token_operations.delegate_execution_record_store import (
    delegate_record_archive_path, read_delegate_record_bytes,
)
from spendguard.manage.token_operations.execution_journal import EXECUTION_INFERENTIAL_AUTHORITY
from spendguard.platform import home_reclaim, home_reclaim_processing

COMPACTION_TEST_NOW = datetime(2026, 11, 17, tzinfo=timezone.utc)
COMPACTION_TEST_OLD = COMPACTION_TEST_NOW - timedelta(days=30)
COMPACTION_TEST_YOUNG = COMPACTION_TEST_NOW - timedelta(hours=1)
COMPACTION_TEST_PAYLOAD = b"repeated execution evidence " * 10000
COMPACTION_GZIP_TIMESTAMP_OFFSET = 4
COMPACTION_GZIP_DIFFERENT_TIMESTAMP_BYTE = 1


def create_compaction_test_execution(home, name, state):
    unit = home / 'delegate-executions' / name
    unit.mkdir(parents=True)
    (unit / 'state.json').write_text(json.dumps({'state': state, 'exit_code': None,
                                                 'terminal_authority': EXECUTION_INFERENTIAL_AUTHORITY}))
    (unit / 'events.jsonl').write_text(json.dumps({'phase': 'end', 'state': state}) + '\n')
    (unit / 'stdout.txt').write_bytes(COMPACTION_TEST_PAYLOAD)
    for entry in [unit, *unit.iterdir()]:
        os.utime(entry, (COMPACTION_TEST_OLD.timestamp(), COMPACTION_TEST_OLD.timestamp()))
    return unit


def exercise_execution_compaction():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        done = create_compaction_test_execution(home, 'done', 'success')
        running = create_compaction_test_execution(home, 'running', 'running')
        lost = create_compaction_test_execution(home, 'lost', 'lost')
        wait_for_filesystem_clock_past_tree(home, done, running, lost)
        def reclaim():
            return home_reclaim.reclaim_home_artifacts(home=str(home), apply=True,
                                                       now_utc=COMPACTION_TEST_NOW.isoformat())
        def interrupted_unlink(pending, journal):
            (pending / 'stdout.txt').unlink()
            return 0, OSError('simulated interruption')
        with patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value=set()):
            with patch.object(home_reclaim_processing, 'reclaim_unlink_pending_tree', interrupted_unlink):
                first = reclaim()
            archive = delegate_record_archive_path(done)
            assert first['failures'] and archive.is_file() and not done.exists()
            assert running.exists()
            with tempfile.NamedTemporaryFile(dir=archive.parent, prefix=archive.name, delete=False) as interrupted:
                interrupted.write(b'partial archive')
                stray = Path(interrupted.name)
            second = reclaim()
            assert not second['failures'], second['failures']
            assert stray.exists()
            assert archive.is_file() and not done.exists()
            assert read_delegate_record_bytes(done, 'stdout.txt') == COMPACTION_TEST_PAYLOAD
            assert second['categories']['delegate_executions']['compacted'] == 2
            assert read_delegate_record_bytes(lost, 'stdout.txt') == COMPACTION_TEST_PAYLOAD
            assert archive.stat().st_size < len(COMPACTION_TEST_PAYLOAD)
            reclaim()
            assert archive.is_file() and running.exists()


def exercise_compaction_concurrent_write():
    from spendguard.manage import token_operations
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        done = create_compaction_test_execution(home, 'changed', 'success')
        wait_for_filesystem_clock_past_tree(home, done)
        original = token_operations.ensure_verified_delegate_record_archive
        calls = []

        def write_after_archive(*args, **kwargs):
            original(*args, **kwargs)
            calls.append(args[0])
            if len(calls) == 2:
                (args[0] / 'stdout.txt').write_bytes(b'new evidence')

        with patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value=set()), \
             patch.object(token_operations, 'ensure_verified_delegate_record_archive', write_after_archive):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True,
                                                        now_utc=COMPACTION_TEST_NOW.isoformat())
        assert report['refusals'] and done.is_dir()
        assert (done / 'stdout.txt').read_bytes() == b'new evidence'
        for entry in [done, *done.iterdir()]:
            os.utime(entry, (COMPACTION_TEST_OLD.timestamp(), COMPACTION_TEST_OLD.timestamp()))
        wait_for_filesystem_clock_past_tree(home, done)
        with patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value=set()):
            retry = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True,
                                                       now_utc=COMPACTION_TEST_NOW.isoformat())
        assert retry['refusals'] and done.is_dir()
        assert (done / 'stdout.txt').read_bytes() == b'new evidence'


def exercise_linked_lost_compaction():
    from spendguard.manage.token_operations import DELEGATE_JOBS_DATABASE_FILENAME, delegate_jobs, execution_journal

    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch).resolve()
        store = home / 'delegate-executions'
        execution_id = 'linked-lost'
        unit = store / execution_id
        unit.mkdir(parents=True)
        (unit / execution_journal.EXECUTION_LOCK_FILENAME).touch()
        (unit / execution_journal.EXECUTION_STATE_FILENAME).write_text(json.dumps({
            'execution_id': execution_id, 'state': 'running', 'exit_code': None, 'owner_pid': 0,
        }))
        for name in execution_journal.EXECUTION_PAYLOAD_FILENAMES.values():
            (unit / name).touch()
        row = {'job_id': 'job', 'execution_id': execution_id, 'state': 'lost', 'provider': 'fixture'}
        with patch.dict(os.environ, {'SPENDGUARD_EXECUTION_STORE': str(store)}):
            execution_journal.terminalize_durable_execution(execution_id, 'lost', root=store)
            with sqlite3.connect(home / DELEGATE_JOBS_DATABASE_FILENAME) as database:
                database.execute('CREATE TABLE delegate_jobs (job_id TEXT, execution_id TEXT, state TEXT, provider TEXT)')
                database.execute('INSERT INTO delegate_jobs VALUES (?, ?, ?, ?)', tuple(row.values()))
            memory = sqlite3.connect(':memory:')
            memory.execute('CREATE TABLE delegate_jobs (job_id TEXT, state TEXT)')
            memory.execute('INSERT INTO delegate_jobs VALUES (?, ?)', (row['job_id'], row['state']))
            with (patch.object(delegate_jobs, '_delegate_job_row', return_value=row),
                  patch.object(delegate_jobs, '_open_delegate_jobs_connection', return_value=memory),
                  patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value=set())):
                before = delegate_jobs.recover_delegate_job_execution('job')
                for entry in [unit, *unit.iterdir()]:
                    os.utime(entry, (COMPACTION_TEST_OLD.timestamp(), COMPACTION_TEST_OLD.timestamp()))
                wait_for_filesystem_clock_past_tree(home, unit)
                with sqlite3.connect(home / DELEGATE_JOBS_DATABASE_FILENAME) as database:
                    database.execute('UPDATE delegate_jobs SET provider = ?',
                                     (delegate_jobs.DELEGATE_JOB_CHILD_COMPLETION_PROVIDER,))
                result = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True,
                                                            now_utc=COMPACTION_TEST_NOW.isoformat())
                assert result['categories']['delegate_executions']['compacted'] == 1, result
                assert delegate_jobs.recover_delegate_job_execution('job') == before
            memory.close()


def exercise_existing_execution_archive():
    from spendguard.manage.token_operations.delegate_execution_record_store import ensure_verified_delegate_record_archive
    from spendguard.platform.home_reclaim_exclusive_rename import reclaim_rename_without_replacement

    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch).resolve()
        matching = create_compaction_test_execution(home, 'matching', 'success')
        conflicting = create_compaction_test_execution(home, 'conflicting', 'success')
        for unit in (matching, conflicting):
            ensure_verified_delegate_record_archive(unit, delegate_record_archive_path(unit),
                                                    rename_without_replacement=reclaim_rename_without_replacement)
        conflict_archive = delegate_record_archive_path(conflicting)
        archive_bytes = bytearray(conflict_archive.read_bytes())
        archive_bytes[COMPACTION_GZIP_TIMESTAMP_OFFSET] = COMPACTION_GZIP_DIFFERENT_TIMESTAMP_BYTE
        conflict_archive.write_bytes(archive_bytes)
        wait_for_filesystem_clock_past_tree(home, matching, conflicting)
        with patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value=set()):
            result = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True,
                                                        now_utc=COMPACTION_TEST_NOW.isoformat())
        assert not matching.exists() and delegate_record_archive_path(matching).is_file(), result
        assert read_delegate_record_bytes(matching, 'stdout.txt') == COMPACTION_TEST_PAYLOAD
        assert conflicting.is_dir() and conflict_archive.read_bytes() == archive_bytes
        assert any('delegate record archive conflict' in item['reason'] for item in result['refusals']), result


def exercise_abandoned_running_execution():
    from spendguard.manage.token_operations import DELEGATE_JOBS_DATABASE_FILENAME

    with tempfile.TemporaryDirectory() as scratch:
        home = Path(scratch).resolve()
        unit = create_compaction_test_execution(home, 'lost-running', 'running')
        with sqlite3.connect(home / DELEGATE_JOBS_DATABASE_FILENAME) as database:
            database.execute('CREATE TABLE delegate_jobs (execution_id TEXT, state TEXT)')
            database.execute('INSERT INTO delegate_jobs VALUES (?, ?)', (unit.name, 'lost'))
        for entry in [unit, *unit.iterdir()]:
            os.utime(entry, (COMPACTION_TEST_YOUNG.timestamp(), COMPACTION_TEST_YOUNG.timestamp()))
        wait_for_filesystem_clock_past_tree(home, unit)
        with patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value=set()):
            young = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True,
                                                       now_utc=COMPACTION_TEST_NOW.isoformat())
            assert unit.is_dir() and not delegate_record_archive_path(unit).exists(), young
            assert 'owner lost; waiting' in str(young), young
            for entry in [unit, *unit.iterdir()]:
                os.utime(entry, (COMPACTION_TEST_OLD.timestamp(), COMPACTION_TEST_OLD.timestamp()))
            wait_for_filesystem_clock_past_tree(home, unit)
            old = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True,
                                                     now_utc=COMPACTION_TEST_NOW.isoformat())
        assert not unit.exists() and delegate_record_archive_path(unit).is_file(), old
        assert read_delegate_record_bytes(unit, 'stdout.txt') == COMPACTION_TEST_PAYLOAD


if __name__ == '__main__':
    exercise_execution_compaction()
    exercise_compaction_concurrent_write()
    exercise_linked_lost_compaction()
    exercise_existing_execution_archive()
    exercise_abandoned_running_execution()
    print('OK test_delegate_execution_record_compaction')
