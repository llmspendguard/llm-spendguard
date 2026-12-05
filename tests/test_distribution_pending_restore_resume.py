"""Interrupted user-site rollback is reported read-only and resumed before apply."""
import contextlib
import io
import json
import multiprocessing
import tempfile
from pathlib import Path
from unittest import mock

from spendguard.platform import distribution, distribution_user_site
from spendguard.manage.admission import gate

RESTORE_PROCESS_WAIT_SECONDS = 10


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
                 'sha': 'fixture', 'dirty': False, 'gate_enforcing': True}
        plan = {'site': str(site), 'externally_managed': False}
        def artifacts(_site):
            return [old] if old.exists() else []
        with mock.patch.object(distribution, 'distribution_config_value', side_effect=lambda key: 2 if key == distribution_user_site.USER_SITE_BACKUP_RETENTION_SETTING else str(quarantine)), \
                mock.patch.object(distribution_user_site, 'recorded_distribution_user_artifacts', side_effect=artifacts), \
                mock.patch.object(distribution_user_site, 'prepare_selected_distribution_user_runtime'), \
                mock.patch.object(distribution, 'probe_distribution_interpreter', return_value=proof), \
                mock.patch.object(distribution.fleet, '_refresh_editable_install'), \
                mock.patch.object(distribution.setup, 'install_hook', return_value=0):
            args = ('fixture-python', {}, None, {'fixture-python': plan}, 'wheel', target,
                    {'install_timeout_s': 1}, 'checkout')
            first = distribution.converge_editable_dev_venv_after_live_probe(*args)
            assert first[1] is None and len(list(quarantine.iterdir())) == 1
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
        assert list(quarantine_root.iterdir()) == [quarantine]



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
            assert persisted.wait(RESTORE_PROCESS_WAIT_SECONDS), 'restore did not persist removal before timeout'
            process.terminate()
            process.join(RESTORE_PROCESS_WAIT_SECONDS)
            assert not process.is_alive(), 'restore process did not terminate'
            assert process.exitcode != 0, 'restore process exited without interruption'
        finally:
            if process.is_alive():
                process.terminate()
            process.join(RESTORE_PROCESS_WAIT_SECONDS)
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


if __name__ == '__main__':
    failures = []
    cases = [('backup_retention', guard_distribution_committed_backup_retention, ()),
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
