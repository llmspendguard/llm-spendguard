"""Interrupted user-site rollback is reported read-only and resumed before apply."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-pending-restore-resume-")
import contextlib
import fcntl
import io
import json
import multiprocessing
import os
import tempfile
import threading
from pathlib import Path
from unittest import mock

from _runner_budget_calibration import scaled_test_hang_guard_seconds
from spendguard.platform import distribution, distribution_user_site
from spendguard.manage.admission import gate



def guard_pending_invalid_configuration():
    with mock.patch('spendguard.platform.host_scheduler_boundary.require_host_installation_consistency'), \
            mock.patch.object(distribution, 'distribution_config_value', return_value=object()):
        invalid = distribution.distribute_fleet()
        assert invalid['summary']['unreviewed'] and invalid['exit_code'] != 0


def guard_pending_distribution_restore_resume(mode):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        metadata = site / 'llm_spendguard-old.dist-info'
        metadata.mkdir()
        (metadata / 'METADATA').write_text('Name: llm-spendguard\n')
        (metadata / 'RECORD').write_text('')
        hook = site / 'usercustomize.py'
        hook.write_bytes(b'original hook')
        before = distribution_user_site.snapshot_distribution_artifact_tree([metadata, hook], site)
        quarantine_root = root / 'quarantine'
        quarantine = distribution_user_site.quarantine_distribution_user_artifacts(site, [metadata], quarantine_root)
        hook.write_bytes(b'replacement hook')
        original_write = distribution_user_site.write_distribution_restore_audit

        def interrupted_audit_write(audit, state):
            original_write(audit, state)
            if state.get('replacement_removed'):
                raise KeyboardInterrupt()

        with mock.patch.object(distribution_user_site, 'write_distribution_restore_audit', side_effect=interrupted_audit_write):
            try:
                distribution_user_site.restore_quarantined_distribution_user_artifacts(quarantine)
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError('restore did not interrupt')
        interrupted = {str(p.relative_to(site)): p.read_bytes() for p in site.rglob('*') if p.is_file()}
        with mock.patch.object(distribution, 'distribution_config_value', return_value=str(quarantine_root)):
            if mode in ('check', 'dry_run'):
                with mock.patch.object(distribution, 'resolve_distribution_target', side_effect=RuntimeError('stop')):
                    result = distribution.distribute_fleet(**{mode: True})
                assert str(quarantine / 'audit.json') in result['summary']['unreviewed']
                assert interrupted == {str(p.relative_to(site)): p.read_bytes() for p in site.rglob('*') if p.is_file()}
            elif mode == 'doctor':
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    assert gate._report_doctor_pending_user_site_restores() is True
                assert 'UNREVIEWED' in output.getvalue() and str(quarantine) in output.getvalue()
                assert interrupted == {str(p.relative_to(site)): p.read_bytes() for p in site.rglob('*') if p.is_file()}
            else:
                with mock.patch('spendguard.platform.host_scheduler_boundary.require_host_installation_consistency'), \
                        mock.patch.object(distribution.fleet, 'registered_interpreters'), \
                        mock.patch.object(distribution.fleet, 'running_consumers'), \
                        mock.patch.object(distribution, 'resolve_distribution_target', side_effect=RuntimeError('stop')):
                    distribution.distribute_fleet()
                assert distribution.review_distribution_pending_restores(resume=False) == [], 'pending restore was not resumed'
                after = distribution_user_site.snapshot_distribution_artifact_tree([metadata, hook], site)
                assert before == after, 'resumed restore did not recover original artifacts'



def guard_doctor_pending_restore_exit_code():
    with mock.patch.object(gate, '_report_doctor_consumer_registry_audit', return_value=False), \
            mock.patch.object(gate, '_report_doctor_pending_user_site_restores', return_value=True), \
            contextlib.redirect_stdout(io.StringIO()):
        assert gate.control_gate_runtime('doctor') != 0


def guard_distribution_success_commit_and_idempotent_apply():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        old = site / 'old'
        old.write_text('old')
        quarantine = root / 'quarantine'
        target = {'version': 'fixture', 'sha': 'fixture'}
        proof = {'confirmed': True, 'version': 'fixture', 'metadata_version': 'fixture',
                 'sha': 'fixture', 'dirty': False, 'gate_enforcing': True, 'import_path': str(site / 'runtime' / '__init__.py')}
        plan = {'site': str(site), 'externally_managed': False}
        def artifacts(_site):
            return [old] if old.exists() else []
        with mock.patch.object(distribution, 'distribution_config_value', side_effect=lambda key: 2 if key == distribution_user_site.USER_SITE_BACKUP_RETENTION_SETTING else str(quarantine)), \
                mock.patch.object(distribution_user_site, 'recorded_distribution_user_artifacts', side_effect=artifacts), \
                mock.patch.object(distribution_user_site, 'prepare_selected_distribution_user_runtime', return_value=site / 'runtime'), \
                mock.patch.object(distribution, 'probe_distribution_interpreter', return_value=proof), \
                mock.patch.object(distribution.fleet, '_refresh_editable_install'), \
                mock.patch.object(distribution_user_site, 'install_selected_distribution_user_hook', return_value=0):
            args = ('fixture-python', {}, None, {'fixture-python': plan}, 'wheel', target,
                    {'install_timeout_s': 1, 'probe_timeout_s': 1}, 'checkout')
            first = distribution.converge_editable_dev_venv_after_live_probe(*args)
            assert first[1] is None and len([path for path in quarantine.iterdir() if path.is_dir() and not path.is_symlink()]) == 1
            assert distribution.review_distribution_pending_restores(resume=False) == []
            before = list(quarantine.iterdir())
            second = distribution.converge_editable_dev_venv_after_live_probe(*args)
            assert second[1] is None and list(quarantine.iterdir()) == before and not old.exists()


def guard_committed_distribution_backup_is_never_resumed():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        old = site / 'old'
        old.write_text('old')
        quarantine_root = root / 'quarantine'
        quarantine = distribution_user_site.quarantine_distribution_user_artifacts(site, [old], quarantine_root)
        replacement = site / 'replacement'
        replacement.write_text('new')
        distribution_user_site.commit_distribution_user_quarantine(quarantine)
        with mock.patch.object(distribution, 'distribution_config_value', return_value=str(quarantine_root)):
            assert distribution.review_distribution_pending_restores(resume=False) == []
            assert distribution.review_distribution_pending_restores(resume=True) == []
        distribution_user_site.restore_quarantined_distribution_user_artifacts(quarantine)
        assert replacement.read_text() == 'new' and not old.exists()
        assert [path for path in quarantine_root.iterdir() if path.is_dir() and not path.is_symlink()] == [quarantine]



def guard_distribution_committed_backup_retention():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        quarantine_root = root / 'quarantine'
        retained_count = 2
        committed = []
        for _ in range(retained_count + 2):
            backup = distribution_user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)
            distribution_user_site.commit_distribution_user_quarantine(backup)
            committed.append(backup)
        pending = distribution_user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)
        distribution_user_site.prune_committed_distribution_user_backups(committed[-1], retained_count)
        assert pending.exists() and committed[-1].exists()
        assert sum(path.exists() for path in committed) == retained_count
        audit = json.loads((committed[-1] / distribution_user_site.USER_SITE_AUDIT_FILENAME).read_text())
        assert len(audit['pruned_backups']) == len(committed) - retained_count
        assert all(event['state'] == 'deleted' for event in audit['pruned_backups'])

def guard_distribution_healthy_apply_retries_retention(mode):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        quarantine_root = root / 'quarantine'
        retained_count = 1
        for _ in range(retained_count + 2):
            backup = distribution_user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)
            distribution_user_site.commit_distribution_user_quarantine(backup)
        target = {'version': 'fixture', 'sha': 'fixture'}
        proof = {'confirmed': True, 'version': 'fixture', 'metadata_version': 'fixture',
                 'sha': 'fixture', 'dirty': False, 'gate_enforcing': True, 'import_path': str(site / 'runtime' / '__init__.py')}
        plan = {'site': str(site), 'externally_managed': False}
        args = ('fixture-python', {}, None, {'fixture-python': plan}, 'wheel', target,
                {'install_timeout_s': 1, 'probe_timeout_s': 1}, 'checkout')
        prune = distribution_user_site.prune_distribution_user_site_backups
        calls = []

        def fail_retention_then_retry(*prune_args):
            calls.append(True)
            if mode == 'persistent' or (mode == 'retry' and len(calls) == 1):
                raise OSError('retention unavailable')
            return prune(*prune_args)

        with mock.patch.object(distribution, 'distribution_config_value', side_effect=lambda key: retained_count if key == distribution_user_site.USER_SITE_BACKUP_RETENTION_SETTING else str(quarantine_root)), \
                mock.patch.object(distribution, 'probe_distribution_interpreter', return_value=proof), \
                mock.patch.object(distribution_user_site, 'prepare_selected_distribution_user_runtime', return_value=site / 'runtime'), \
                mock.patch.object(distribution_user_site, 'install_selected_distribution_user_hook', return_value=0), \
                mock.patch.object(distribution_user_site, 'prune_distribution_user_site_backups', side_effect=fail_retention_then_retry):
            first = distribution.converge_editable_dev_venv_after_live_probe(*args)
            if mode != 'interrupted':
                assert first[1] and 'retention' in first[1].lower()
            second = distribution.converge_editable_dev_venv_after_live_probe(*args)
            if mode == 'persistent':
                assert second[1] and 'retention' in second[1].lower()
            else:
                assert second[1] is None
                assert len([path for path in quarantine_root.iterdir() if path.is_dir() and not path.is_symlink()]) == retained_count


def guard_distribution_restored_backup_retention():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        quarantine_root = root / 'quarantine'
        retained_count = 2
        backups = []
        for _ in range(retained_count + 3):
            backup = distribution_user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)
            distribution_user_site.restore_quarantined_distribution_user_artifacts(backup)
            backups.append(backup)
        pending = distribution_user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)
        distribution_user_site.prune_distribution_user_site_backups(site, quarantine_root, retained_count)
        assert pending.exists(), 'unverified restore must survive'
        assert backups[-1].exists(), 'newest restorable backup must survive'
        assert sum(backup.exists() for backup in backups) == retained_count
        audit = json.loads((backups[-1] / distribution_user_site.USER_SITE_AUDIT_FILENAME).read_text())
        assert len(audit['pruned_backups']) == len(backups) - retained_count
        assert all(event['state'] == 'deleted' for event in audit['pruned_backups'])



def pause_distribution_after_commit_before_prune(site, quarantine_root, persisted, pause_pipe):
    target = {'version': 'fixture', 'sha': 'fixture'}
    proof = {'confirmed': True, 'version': 'fixture', 'metadata_version': 'fixture',
             'sha': 'fixture', 'dirty': False, 'gate_enforcing': True, 'import_path': str(site / 'runtime' / '__init__.py')}
    plan = {'site': str(site), 'externally_managed': False}
    original_commit = distribution_user_site.commit_distribution_user_quarantine

    def commit_then_pause(quarantine):
        original_commit(quarantine)
        persisted.set()
        pause_pipe.recv()
        raise AssertionError('apply resumed without process termination')

    with mock.patch.object(distribution, 'distribution_config_value', side_effect=lambda key: 1 if key == distribution_user_site.USER_SITE_BACKUP_RETENTION_SETTING else str(quarantine_root)), \
            mock.patch.object(distribution_user_site, 'recorded_distribution_user_artifacts', return_value=[]), \
            mock.patch.object(distribution_user_site, 'prepare_selected_distribution_user_runtime', return_value=site / 'runtime'), \
            mock.patch.object(distribution_user_site, 'commit_distribution_user_quarantine', side_effect=commit_then_pause), \
            mock.patch.object(distribution, 'probe_distribution_interpreter', side_effect=[{}, proof, proof]), \
            mock.patch.object(distribution.fleet, '_refresh_editable_install'), \
            mock.patch.object(distribution_user_site, 'install_selected_distribution_user_hook', return_value=0):
        distribution.converge_editable_dev_venv_after_live_probe(
            'fixture-python', {}, None, {'fixture-python': plan}, 'wheel', target,
            {'install_timeout_s': 1, 'probe_timeout_s': 1}, 'checkout')


def guard_distribution_killed_after_commit_recovers_retention():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        quarantine_root = root / 'quarantine'
        previous = distribution_user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)
        distribution_user_site.commit_distribution_user_quarantine(previous)
        context = multiprocessing.get_context('spawn')
        persisted = context.Event()
        pause_reader, pause_writer = context.Pipe(duplex=False)
        process = context.Process(target=pause_distribution_after_commit_before_prune,
                                  args=(site, quarantine_root, persisted, pause_reader))
        process.start()
        try:
            assert persisted.wait(scaled_test_hang_guard_seconds()), 'commit did not complete before timeout'
            with mock.patch.object(distribution, 'distribution_config_value', return_value=str(quarantine_root)):
                assert distribution.review_distribution_pending_restores(resume=False) == []
            process.terminate()
            process.join(scaled_test_hang_guard_seconds())
            assert process.exitcode is not None and process.exitcode != 0
        finally:
            if process.is_alive():
                process.terminate()
            process.join(scaled_test_hang_guard_seconds())
            pause_reader.close()
            pause_writer.close()
        assert len([path for path in quarantine_root.iterdir() if path.is_dir() and not path.is_symlink()]) == 2
        target = {'version': 'fixture', 'sha': 'fixture'}
        proof = {'confirmed': True, 'version': 'fixture', 'metadata_version': 'fixture',
                 'sha': 'fixture', 'dirty': False, 'gate_enforcing': True, 'import_path': str(site / 'runtime' / '__init__.py')}
        plan = {'site': str(site), 'externally_managed': False}
        with mock.patch.object(distribution, 'distribution_config_value', side_effect=lambda key: 1 if key == distribution_user_site.USER_SITE_BACKUP_RETENTION_SETTING else str(quarantine_root)), \
                mock.patch.object(distribution_user_site, 'prepare_selected_distribution_user_runtime', return_value=site / 'runtime'), \
                mock.patch.object(distribution, 'probe_distribution_interpreter', return_value=proof):
            result = distribution.converge_editable_dev_venv_after_live_probe(
                'fixture-python', {}, None, {'fixture-python': plan}, 'wheel', target,
                {'install_timeout_s': 1, 'probe_timeout_s': 1}, 'checkout')
        assert result[1] is None
        assert len([path for path in quarantine_root.iterdir() if path.is_dir() and not path.is_symlink()]) == 1


def guard_distribution_repeated_failed_applies_retain_verified_snapshots():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        metadata = site / 'llm_spendguard-old.dist-info'
        metadata.mkdir()
        (metadata / 'METADATA').write_text('Name: llm-spendguard\n')
        (metadata / 'RECORD').write_text('')
        quarantine_root = root / 'quarantine'
        retained_count = 2
        target = {'version': 'fixture', 'sha': 'fixture'}
        plan = {'site': str(site), 'externally_managed': False}
        with mock.patch.object(distribution, 'distribution_config_value', side_effect=lambda key: retained_count if key == distribution_user_site.USER_SITE_BACKUP_RETENTION_SETTING else str(quarantine_root)), \
                mock.patch.object(distribution_user_site, 'recorded_distribution_user_artifacts', return_value=[metadata]), \
                mock.patch.object(distribution_user_site, 'prepare_selected_distribution_user_runtime', return_value=site / 'runtime'), \
                mock.patch.object(distribution, 'probe_distribution_interpreter', return_value={}), \
                mock.patch.object(distribution_user_site, 'install_selected_distribution_user_hook', side_effect=RuntimeError('fixture install failure')):
            for _ in range(retained_count + 3):
                result = distribution.converge_editable_dev_venv_after_live_probe(
                    'fixture-python', {}, None, {'fixture-python': plan}, 'wheel', target,
                    {'install_timeout_s': 1, 'probe_timeout_s': 1}, 'checkout')
                assert result[1] and 'prior installation restored' in result[1], result
                assert (metadata / 'METADATA').read_text() == 'Name: llm-spendguard\n'
                assert len([path for path in quarantine_root.iterdir() if path.is_dir() and not path.is_symlink()]) <= retained_count
        audits = [json.loads((path / distribution_user_site.USER_SITE_AUDIT_FILENAME).read_text())
                  for path in quarantine_root.iterdir() if path.is_dir() and not path.is_symlink()]
        assert all(audit.get('restored') is True and audit['snapshot'] for audit in audits)
        assert any(event['state'] == 'deleted' for audit in audits for event in audit.get('pruned_backups', []))


def pause_distribution_restore_after_persisted_removal(quarantine, persisted, pause_pipe):
    original_write = distribution_user_site.write_distribution_restore_audit

    def persist_then_pause(audit, state):
        original_write(audit, state)
        if state.get('replacement_removed'):
            persisted.set()
            pause_pipe.recv()
            raise AssertionError('restore resumed without process termination')

    with mock.patch.object(distribution_user_site, 'write_distribution_restore_audit', side_effect=persist_then_pause):
        distribution_user_site.restore_quarantined_distribution_user_artifacts(quarantine)


def guard_distribution_process_kill_restore_resume():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        metadata = site / 'llm_spendguard-old.dist-info'
        metadata.mkdir()
        (metadata / 'METADATA').write_text('Name: llm-spendguard\n')
        (metadata / 'RECORD').write_text('')
        hook = site / 'usercustomize.py'
        hook.write_bytes(b'original hook')
        before = distribution_user_site.snapshot_distribution_artifact_tree([metadata, hook], site)
        quarantine_root = root / 'quarantine'
        quarantine = distribution_user_site.quarantine_distribution_user_artifacts(site, [metadata], quarantine_root)
        hook.write_bytes(b'replacement hook')
        context = multiprocessing.get_context('spawn')
        persisted = context.Event()
        pause_reader, pause_writer = context.Pipe(duplex=False)
        process = context.Process(target=pause_distribution_restore_after_persisted_removal,
                                  args=(quarantine, persisted, pause_reader))
        process.start()
        try:
            assert persisted.wait(scaled_test_hang_guard_seconds()), 'restore did not persist removal before timeout'
            process.terminate()
            process.join(scaled_test_hang_guard_seconds())
            assert not process.is_alive(), 'restore process did not terminate'
            assert process.exitcode != 0, 'restore process exited without interruption'
        finally:
            if process.is_alive():
                process.terminate()
            process.join(scaled_test_hang_guard_seconds())
            pause_reader.close()
            pause_writer.close()
        with mock.patch.object(distribution, 'distribution_config_value', return_value=str(quarantine_root)), \
                mock.patch('spendguard.platform.host_scheduler_boundary.require_host_installation_consistency'), \
                mock.patch.object(distribution.fleet, 'registered_interpreters'), \
                mock.patch.object(distribution.fleet, 'running_consumers'), \
                mock.patch.object(distribution, 'resolve_distribution_target', side_effect=RuntimeError('stop')):
            distribution.distribute_fleet()
            assert distribution.review_distribution_pending_restores(resume=False) == [], 'killed restore was not resumed'
        after = distribution_user_site.snapshot_distribution_artifact_tree([metadata, hook], site)
        assert before == after, 'resumed restore did not recover original artifacts'


def guard_distribution_snapshotting_retention_and_orphan_gap():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        hook = site / 'usercustomize.py'
        hook.write_text('original')
        quarantine_root = root / 'quarantine'
        retained_count = 2
        for _ in range(retained_count + 2):
            with mock.patch.object(distribution_user_site.shutil, 'copy2', side_effect=OSError('copy failed')):
                try:
                    distribution_user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)
                except OSError:
                    pass
                else:
                    raise AssertionError('copy did not fail')
            snapshot = next(path for path in quarantine_root.iterdir() if path.is_dir() and not path.is_symlink())
            assert json.loads((snapshot / distribution_user_site.USER_SITE_AUDIT_FILENAME).read_text())['state'] == 'snapshotting'
            assert hook.read_text() == 'original'
            distribution_user_site.prune_distribution_user_site_backups(site, quarantine_root, retained_count)
            assert not [path for path in quarantine_root.iterdir() if path.is_dir() and not path.is_symlink()]
        orphan = quarantine_root / 'legacy'
        orphan.mkdir()
        (orphan / 'payload').write_text('legacy')
        try:
            distribution_user_site.prune_distribution_user_site_backups(site, quarantine_root, retained_count)
        except RuntimeError as exc:
            assert str(orphan) in str(exc) and 'bytes' in str(exc) and 'not proven unused' in str(exc)
        else:
            raise AssertionError('orphan gap was not reported')
        assert orphan.exists()
        with mock.patch.object(distribution, 'distribution_config_value', return_value=str(quarantine_root)):
            assert str(orphan) in str(distribution.review_distribution_pending_restores(resume=False))


def pause_distribution_quarantine_after_mkdir(site, quarantine_root, persisted, pause_pipe):
    original_mkdir = distribution_user_site.os.mkdir

    def mkdir_then_pause(*args, **kwargs):
        path = original_mkdir(*args, **kwargs)
        if Path(args[0]).name.startswith(distribution_user_site.USER_SITE_STAGING_PREFIX):
            persisted.set()
            pause_pipe.recv()
            raise SystemExit()
        return path

    with distribution_user_site.lock_distribution_user_site_processes(site, quarantine_root):
        with mock.patch.object(distribution_user_site.os, 'mkdir', side_effect=mkdir_then_pause):
            distribution_user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)


def guard_distribution_concurrent_quarantine_root_creation():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        quarantine_root = home / 'quarantine'
        arrivals = threading.Barrier(2, timeout=scaled_test_hang_guard_seconds())
        results = []
        failures = []

        def create_root():
            try:
                arrivals.wait()
                results.append(distribution_user_site.verify_distribution_quarantine_root(quarantine_root, create=True))
            except Exception as error:
                failures.append(error)

        with mock.patch('spendguard.platform.host_scheduler_boundary.configured_distribution_quarantine_home', return_value=home):
            workers = [threading.Thread(target=create_root) for _ in range(arrivals.parties)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(scaled_test_hang_guard_seconds())
            assert all(not worker.is_alive() for worker in workers)
            assert not failures, failures
            assert len(results) == arrivals.parties and len(set(results)) == 1


def guard_distribution_legacy_adoption_overlaps_staging():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        quarantine_root = home / 'quarantine'
        quarantine_root.mkdir()
        site = home / 'site'
        site.mkdir()
        legacy_entered = threading.Event()
        resume_legacy = threading.Event()
        staging_entered = threading.Event()
        resume_staging = threading.Event()
        failures = []
        original_legacy = distribution_user_site.verify_distribution_legacy_quarantine
        original_mkdir = distribution_user_site.os.mkdir

        def pause_legacy(root):
            if threading.current_thread().name == 'legacy-adopter':
                legacy_entered.set()
                assert resume_legacy.wait(scaled_test_hang_guard_seconds())
            return original_legacy(root)

        def pause_staging(*args, **kwargs):
            result = original_mkdir(*args, **kwargs)
            if Path(args[0]).name.startswith(distribution_user_site.USER_SITE_STAGING_PREFIX):
                staging_entered.set()
                assert resume_staging.wait(scaled_test_hang_guard_seconds())
            return result

        def run_legacy():
            try:
                distribution_user_site.verify_distribution_quarantine_root(quarantine_root)
            except Exception as error:
                failures.append(error)

        def run_publisher():
            try:
                distribution_user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)
            except Exception as error:
                failures.append(error)

        with mock.patch('spendguard.platform.host_scheduler_boundary.configured_distribution_quarantine_home', return_value=home.resolve()), \
                mock.patch.object(distribution_user_site, 'verify_distribution_legacy_quarantine', side_effect=pause_legacy), \
                mock.patch.object(distribution_user_site.os, 'mkdir', side_effect=pause_staging):
            first = threading.Thread(target=run_legacy, name='legacy-adopter')
            second = threading.Thread(target=run_publisher, name='legacy-publisher')
            first.start()
            try:
                assert legacy_entered.wait(scaled_test_hang_guard_seconds())
                descriptor = os.open(quarantine_root, os.O_RDONLY)
                try:
                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        serialized = True
                    else:
                        serialized = False
                        fcntl.flock(descriptor, fcntl.LOCK_UN)
                finally:
                    os.close(descriptor)
                second.start()
                if not serialized:
                    assert staging_entered.wait(scaled_test_hang_guard_seconds())
                    resume_legacy.set()
                    first.join(scaled_test_hang_guard_seconds())
                    assert not first.is_alive()
            finally:
                resume_legacy.set()
                resume_staging.set()
                first.join(scaled_test_hang_guard_seconds())
                if second.ident is not None:
                    second.join(scaled_test_hang_guard_seconds())
            assert not first.is_alive() and not second.is_alive()
            assert not failures, failures


def guard_distribution_overlapping_site_convergences():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        sites = [root / 'first-site', root / 'second-site']
        for site in sites:
            site.mkdir()
        quarantine_root = root / 'quarantine'
        distribution_user_site.verify_distribution_quarantine_root(quarantine_root, create=True)
        persisted = threading.Event()
        resume = threading.Event()
        second_started = threading.Event()
        results = {}
        original_mkdir = distribution_user_site.os.mkdir

        def pause_first_staging(*args, **kwargs):
            result = original_mkdir(*args, **kwargs)
            if (threading.current_thread().name == 'first-convergence'
                    and Path(args[0]).name.startswith(distribution_user_site.USER_SITE_STAGING_PREFIX)):
                persisted.set()
                assert resume.wait(scaled_test_hang_guard_seconds()), 'first convergence did not resume'
            return result

        target = {'version': 'fixture', 'sha': 'fixture'}
        proof = {'confirmed': True, 'version': 'fixture', 'metadata_version': 'fixture',
                 'sha': 'fixture', 'dirty': False, 'gate_enforcing': True, 'import_path': str(root / 'other')}

        def converge_overlapping_site(index):
            if index:
                second_started.set()
            site = sites[index]
            python = str(site)
            plan = {'site': str(site), 'externally_managed': False}
            results[index] = distribution.converge_editable_dev_venv_after_live_probe(
                python, {}, None, {python: plan}, 'wheel', target,
                {'install_timeout_s': 1, 'probe_timeout_s': 1}, 'checkout')

        with mock.patch.object(distribution_user_site.os, 'mkdir', side_effect=pause_first_staging), \
                mock.patch.object(distribution, 'distribution_config_value', side_effect=lambda key: 1 if key == distribution_user_site.USER_SITE_BACKUP_RETENTION_SETTING else str(quarantine_root)), \
                mock.patch.object(distribution, 'probe_distribution_interpreter', return_value=proof), \
                mock.patch.object(distribution_user_site, 'prepare_selected_distribution_user_runtime', return_value=root / 'runtime'), \
                mock.patch.object(distribution_user_site, 'install_selected_distribution_user_hook', return_value=0):
            first = threading.Thread(target=converge_overlapping_site, args=(0,), name='first-convergence')
            second = threading.Thread(target=converge_overlapping_site, args=(1,), name='second-convergence')
            first.start()
            try:
                assert persisted.wait(scaled_test_hang_guard_seconds()), 'first staging was not created'
                descriptor = os.open(quarantine_root, os.O_RDONLY)
                try:
                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        serialized = True
                    else:
                        serialized = False
                        fcntl.flock(descriptor, fcntl.LOCK_UN)
                finally:
                    os.close(descriptor)
                second.start()
                assert second_started.wait(scaled_test_hang_guard_seconds()), 'second convergence did not start'
                if not serialized:
                    second.join(scaled_test_hang_guard_seconds())
                    assert not second.is_alive(), 'second convergence did not finish'
            finally:
                resume.set()
                first.join(scaled_test_hang_guard_seconds())
                if second.ident is not None:
                    second.join(scaled_test_hang_guard_seconds())
            assert not first.is_alive() and not second.is_alive(), 'convergences did not finish'
            assert results[0][1] is None, results[0]
            assert results[1][1] is None, results[1]


def guard_distribution_retention_scan_excludes_staging_publication():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        other_site = root / 'other-site'
        other_site.mkdir()
        quarantine_root = root / 'quarantine'
        committed = distribution_user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)
        distribution_user_site.commit_distribution_user_quarantine(committed)
        other = distribution_user_site.quarantine_distribution_user_artifacts(other_site, [], quarantine_root)
        staging = other.with_name(distribution_user_site.USER_SITE_STAGING_PREFIX
                                  + other.name.removeprefix(distribution_user_site.USER_SITE_FINAL_PREFIX))
        other.rename(staging)
        original_glob = Path.glob
        scans = []

        def publish_when_unserialized(path, pattern, *args, **kwargs):
            entries = list(original_glob(path, pattern, *args, **kwargs))
            if path == quarantine_root and staging.exists():
                descriptor = os.open(quarantine_root, os.O_RDONLY)
                try:
                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        scans.append('serialized')
                    else:
                        fcntl.flock(descriptor, fcntl.LOCK_UN)
                        staging.rename(other)
                        scans.append('published')
                finally:
                    os.close(descriptor)
            return iter(entries)

        with mock.patch.object(Path, 'glob', publish_when_unserialized):
            distribution_user_site.prune_distribution_user_site_backups(site, quarantine_root, 1)
        assert scans and 'published' not in scans, scans
        assert staging.exists() and committed.exists()
        staging.rename(other)
        distribution_user_site.prune_distribution_user_site_backups(site, quarantine_root, 1)
        assert committed.exists() and other.exists()


def guard_distribution_backup_scan_excludes_staging_publication():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        other_site = root / 'other-site'
        other_site.mkdir()
        quarantine_root = root / 'quarantine'
        other = distribution_user_site.quarantine_distribution_user_artifacts(other_site, [], quarantine_root)
        staging = other.with_name(distribution_user_site.USER_SITE_STAGING_PREFIX
                                  + other.name.removeprefix(distribution_user_site.USER_SITE_FINAL_PREFIX))
        other.rename(staging)
        original_glob = Path.glob
        scans = []

        def publish_when_unserialized(path, pattern, *args, **kwargs):
            entries = list(original_glob(path, pattern, *args, **kwargs))
            if path == quarantine_root and staging.exists():
                descriptor = os.open(quarantine_root, os.O_RDONLY)
                try:
                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        scans.append('serialized')
                    else:
                        fcntl.flock(descriptor, fcntl.LOCK_UN)
                        staging.rename(other)
                        scans.append('published')
                finally:
                    os.close(descriptor)
            return iter(entries)

        with mock.patch.object(Path, 'glob', publish_when_unserialized):
            assert not distribution_user_site.has_committed_distribution_user_backup(site, quarantine_root)
        assert scans and 'published' not in scans, scans
        assert staging.exists()
        staging.rename(other)
        assert not distribution_user_site.has_committed_distribution_user_backup(site, quarantine_root)
        assert other.exists()


def guard_distribution_live_staging_check_and_abandonment():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        quarantine_root = root / 'quarantine'
        context = multiprocessing.get_context('spawn')
        persisted = context.Event()
        pause_reader, pause_writer = context.Pipe(duplex=False)
        process = context.Process(target=pause_distribution_quarantine_after_mkdir,
                                  args=(site, quarantine_root, persisted, pause_reader))
        process.start()
        try:
            assert persisted.wait(scaled_test_hang_guard_seconds()), 'staging was not created'
            staging = next(path for path in quarantine_root.iterdir() if path.is_dir() and not path.is_symlink())
            before = {str(path.relative_to(quarantine_root)): (str(path.readlink()) if path.is_symlink() else path.read_bytes() if path.is_file() else None)
                      for path in quarantine_root.rglob('*')}
            with mock.patch.object(distribution, 'distribution_config_value', return_value=str(quarantine_root)), \
                    mock.patch.object(distribution, 'resolve_distribution_target', side_effect=RuntimeError('stop')):
                live = distribution.distribute_fleet(check=True)
                assert str(staging) not in str(live['summary']['unreviewed'])
                assert before == {str(path.relative_to(quarantine_root)): (str(path.readlink()) if path.is_symlink() else path.read_bytes() if path.is_file() else None)
                                  for path in quarantine_root.rglob('*')}
                pause_writer.send(None)
                process.join(scaled_test_hang_guard_seconds())
                assert process.exitcode == 0 and staging.exists()
                abandoned = distribution.distribute_fleet(check=True)
                assert str(staging) in str(abandoned['summary']['unreviewed'])
                assert abandoned['exit_code'] != 0
        finally:
            if process.is_alive():
                process.terminate()
            process.join(scaled_test_hang_guard_seconds())
            pause_reader.close()
            pause_writer.close()


def guard_distribution_staging_published_during_inspection():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        quarantine_root = root / 'quarantine'
        published = distribution_user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)
        staging = published.with_name(distribution_user_site.USER_SITE_STAGING_PREFIX + published.name.removeprefix(distribution_user_site.USER_SITE_FINAL_PREFIX))
        published.rename(staging)
        original_read_text = Path.read_text

        def publish_on_inspection(path, *args, **kwargs):
            if path == staging / distribution_user_site.USER_SITE_AUDIT_FILENAME:
                staging.rename(published)
            return original_read_text(path, *args, **kwargs)

        with mock.patch.object(distribution, 'distribution_config_value', return_value=str(quarantine_root)), \
                mock.patch.object(Path, 'read_text', publish_on_inspection):
            rows = distribution.review_distribution_pending_restores(resume=False)
        assert str(staging) not in str(rows), rows
        assert str(published / distribution_user_site.USER_SITE_AUDIT_FILENAME) in str(rows), rows


def guard_distribution_killed_before_first_quarantine_audit():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        quarantine_root = root / 'quarantine'
        context = multiprocessing.get_context('spawn')
        persisted = context.Event()
        pause_reader, pause_writer = context.Pipe(duplex=False)
        process = context.Process(target=pause_distribution_quarantine_after_mkdir,
                                  args=(site, quarantine_root, persisted, pause_reader))
        process.start()
        try:
            assert persisted.wait(scaled_test_hang_guard_seconds()), 'mkdir did not complete before timeout'
            process.terminate()
            process.join(scaled_test_hang_guard_seconds())
            assert process.exitcode is not None and process.exitcode != 0
        finally:
            if process.is_alive():
                process.terminate()
            process.join(scaled_test_hang_guard_seconds())
            pause_reader.close()
            pause_writer.close()
        staging = [path for path in quarantine_root.iterdir() if path.is_dir() and not path.is_symlink()]
        assert len(staging) == 1 and not (staging[0] / distribution_user_site.USER_SITE_AUDIT_FILENAME).exists()
        before = {str(path.relative_to(quarantine_root)): (str(path.readlink()) if path.is_symlink() else path.read_bytes() if path.is_file() else None)
                  for path in quarantine_root.rglob('*')}
        with mock.patch.object(distribution, 'distribution_config_value', return_value=str(quarantine_root)):
            rows = distribution.review_distribution_pending_restores(resume=False)
            assert str(staging[0]) in str(rows) and str(site) in str(rows) and 'age' in str(rows)
        assert before == {str(path.relative_to(quarantine_root)): (str(path.readlink()) if path.is_symlink() else path.read_bytes() if path.is_file() else None)
                          for path in quarantine_root.rglob('*')}
        target = {'version': 'fixture', 'sha': 'fixture'}
        proof = {'confirmed': True, 'version': 'fixture', 'metadata_version': 'fixture',
                 'sha': 'fixture', 'dirty': False, 'gate_enforcing': True, 'import_path': str(site / 'runtime' / '__init__.py')}
        plan = {'site': str(site), 'externally_managed': False}
        with mock.patch.object(distribution, 'distribution_config_value', side_effect=lambda key: 1 if key == distribution_user_site.USER_SITE_BACKUP_RETENTION_SETTING else str(quarantine_root)), \
                mock.patch.object(distribution_user_site, 'recorded_distribution_user_artifacts', return_value=[]), \
                mock.patch.object(distribution, 'probe_distribution_interpreter', return_value=proof):
            result = distribution.converge_editable_dev_venv_after_live_probe(
                'fixture-python', {}, None, {'fixture-python': plan}, 'wheel', target,
                {'install_timeout_s': 1, 'probe_timeout_s': 1}, 'checkout')
            assert 'staging audit ownership gap' in str(result), result
            assert staging[0].exists()
            assert before == {str(path.relative_to(quarantine_root)): (str(path.readlink()) if path.is_symlink() else path.read_bytes() if path.is_file() else None)
                              for path in quarantine_root.rglob('*')}


def guard_distribution_intent_before_mkdir_recovers():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        quarantine_root = root / 'quarantine'
        mkdir = distribution_user_site.os.mkdir

        def interrupt_staging_mkdir(path, *args, **kwargs):
            if Path(path).name.startswith(distribution_user_site.USER_SITE_STAGING_PREFIX):
                raise KeyboardInterrupt()
            return mkdir(path, *args, **kwargs)

        with mock.patch.object(distribution_user_site.os, 'mkdir', side_effect=interrupt_staging_mkdir):
            try:
                distribution_user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError('intent crash point was not reached')
        assert distribution_user_site.active_distribution_staging_intents(quarantine_root)
        distribution_user_site.prune_distribution_user_site_backups(site, quarantine_root, 1)
        assert not distribution_user_site.active_distribution_staging_intents(quarantine_root)
        with mock.patch.object(distribution, 'distribution_config_value', return_value=str(quarantine_root)):
            assert distribution.review_distribution_pending_restores(resume=False) == []


def guard_distribution_existing_staging_destination_is_untouched():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        quarantine_root = root / 'quarantine'
        distribution_user_site.verify_distribution_quarantine_root(quarantine_root, create=True)
        identifier = distribution_user_site.uuid.uuid4()
        site_key = distribution_user_site.hashlib.sha256(str(site.resolve()).encode()).hexdigest()
        existing = quarantine_root / (distribution_user_site.USER_SITE_STAGING_PREFIX + site_key + '-' + identifier.hex)
        existing.mkdir()
        payload = existing / 'payload'
        payload.write_text('foreign')
        with mock.patch.object(distribution_user_site.uuid, 'uuid4', return_value=identifier):
            try:
                distribution_user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)
            except RuntimeError as exc:
                assert 'staging audit ownership gap' in str(exc)
            else:
                raise AssertionError('existing staging path was accepted')
        assert payload.read_text() == 'foreign'
        assert not distribution_user_site.active_distribution_staging_intents(quarantine_root)
        try:
            distribution_user_site.prune_distribution_user_site_backups(site, quarantine_root, 1)
        except RuntimeError as exc:
            assert 'ownership gap' in str(exc)
        else:
            raise AssertionError('foreign staging path was accepted')
        assert payload.read_text() == 'foreign'


def guard_distribution_restore_conflicts_survive_retention():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        quarantine_root = root / 'quarantine'
        old = distribution_user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)
        (site / 'usercustomize.py').write_bytes(b'current user content')
        distribution_user_site.restore_quarantined_distribution_user_artifacts(old)
        newest = distribution_user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)
        distribution_user_site.commit_distribution_user_quarantine(newest)
        try:
            distribution_user_site.prune_committed_distribution_user_backups(newest, 1)
        except RuntimeError as exc:
            assert 'restore conflicts awaiting operator review' in str(exc) and str(old) in str(exc)
        else:
            raise AssertionError('conflicts were not reported')
        state = json.loads((old / distribution_user_site.USER_SITE_AUDIT_FILENAME).read_text())
        assert (old / state['restore_conflicts'][0]['backup']).read_bytes() == b'current user content'


def guard_distribution_empty_restore_conflicts_allow_retention():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        quarantine_root = root / 'quarantine'
        old = distribution_user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)
        distribution_user_site.restore_quarantined_distribution_user_artifacts(old)
        (old / 'restore-conflicts').mkdir()
        newest = distribution_user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)
        distribution_user_site.commit_distribution_user_quarantine(newest)
        distribution_user_site.prune_committed_distribution_user_backups(newest, 1)
        assert not old.exists()


def guard_distribution_removal_audit_survives_prune():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        quarantine_root = root / 'quarantine'
        old = distribution_user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)
        distribution_user_site.commit_distribution_user_quarantine(old)
        newest = distribution_user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)
        distribution_user_site.commit_distribution_user_quarantine(newest)
        distribution_user_site.prune_committed_distribution_user_backups(newest, 1)
        assert not old.exists()
        sink = quarantine_root / distribution_user_site.USER_SITE_REMOVAL_AUDIT_FILENAME
        events = [json.loads(line) for line in sink.read_text().splitlines()]
        assert any(event['path'] == str(old) and event['state'] == 'committed' and event['reason']
                   for event in events)


def guard_distribution_snapshot_audit_failure_is_named():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        hook = site / 'usercustomize.py'
        hook.write_text('original')
        quarantine_root = root / 'quarantine'
        with mock.patch.object(distribution_user_site, 'write_distribution_restore_audit', side_effect=OSError('audit failed')):
            try:
                distribution_user_site.quarantine_distribution_user_artifacts(site, [], quarantine_root)
            except RuntimeError as exc:
                assert 'audit gap' in str(exc) and str(quarantine_root) in str(exc)
            else:
                raise AssertionError('audit failure was not reported')
        staging = [path for path in quarantine_root.iterdir() if path.is_dir() and not path.is_symlink()]
        assert hook.read_text() == 'original' and len(staging) == 1
        assert not (staging[0] / distribution_user_site.USER_SITE_AUDIT_FILENAME).exists()


if __name__ == '__main__':
    failures = []
    cases = [('concurrent_quarantine_root_creation', guard_distribution_concurrent_quarantine_root_creation, ()),
             ('legacy_adoption_overlaps_staging', guard_distribution_legacy_adoption_overlaps_staging, ()),
             ('overlapping_site_convergences', guard_distribution_overlapping_site_convergences, ()),
             ('retention_scan_excludes_staging_publication', guard_distribution_retention_scan_excludes_staging_publication, ()),
             ('backup_scan_excludes_staging_publication', guard_distribution_backup_scan_excludes_staging_publication, ()),
             ('intent_before_mkdir', guard_distribution_intent_before_mkdir_recovers, ()),
             ('existing_staging_destination', guard_distribution_existing_staging_destination_is_untouched, ()),
             ('live_staging_check', guard_distribution_live_staging_check_and_abandonment, ()),
             ('staging_published_during_inspection', guard_distribution_staging_published_during_inspection, ()),
             ('empty_restore_conflicts_retention', guard_distribution_empty_restore_conflicts_allow_retention, ()),
             ('restore_conflicts_retention', guard_distribution_restore_conflicts_survive_retention, ()),
             ('removal_audit_survives', guard_distribution_removal_audit_survives_prune, ()),
             ('kill_before_quarantine_audit', guard_distribution_killed_before_first_quarantine_audit, ()),
             ('snapshotting_retention', guard_distribution_snapshotting_retention_and_orphan_gap, ()),
             ('snapshot_audit_failure', guard_distribution_snapshot_audit_failure_is_named, ()),
             ('kill_after_commit_retention', guard_distribution_killed_after_commit_recovers_retention, ()),
             ('failed_applies_retention', guard_distribution_repeated_failed_applies_retain_verified_snapshots, ()),
             ('restored_backup_retention', guard_distribution_restored_backup_retention, ()),
             *((f'healthy_retention_{mode}', guard_distribution_healthy_apply_retries_retention, (mode,))
               for mode in ('retry', 'interrupted', 'persistent')),
             ('backup_retention', guard_distribution_committed_backup_retention, ()),
             ('success_idempotent', guard_distribution_success_commit_and_idempotent_apply, ()),
             ('committed_backup', guard_committed_distribution_backup_is_never_resumed, ()),
             ('doctor_pending_exit', guard_doctor_pending_restore_exit_code, ()),
             ('invalid_configuration', guard_pending_invalid_configuration, ()),
             ('process_kill_resume', guard_distribution_process_kill_restore_resume, ())]
    cases.extend((mode, guard_pending_distribution_restore_resume, (mode,))
                 for mode in ('check', 'dry_run', 'doctor', 'resume'))
    for name, guard, arguments in cases:
        try:
            guard(*arguments)
        except Exception as error:
            failures.append(name)
            print(f'[FAIL] {name}: {type(error).__name__}: {error}')
        else:
            print(f'[OK] {name}')
    raise SystemExit(bool(failures))
