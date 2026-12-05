"""Interrupted user-site rollback is reported read-only and resumed before apply."""
import contextlib
import io
import tempfile
from pathlib import Path
from unittest import mock

from spendguard.platform import distribution, distribution_user_site
from spendguard.manage.admission import gate


def guard_pending_distribution_restore_resume():
    with mock.patch.object(distribution, 'distribution_config_value', return_value=object()):
        invalid = distribution.distribute_fleet()
        assert invalid['summary']['unreviewed'] and invalid['exit_code'] != 0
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
            for kwargs in ({'check': True}, {'dry_run': True}):
                with mock.patch.object(distribution, 'resolve_distribution_target', side_effect=RuntimeError('stop')):
                    result = distribution.distribute_fleet(**kwargs)
                assert str(quarantine / 'audit.json') in result['summary']['unreviewed']
                assert interrupted == {str(p.relative_to(site)): p.read_bytes() for p in site.rglob('*') if p.is_file()}
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                gate._report_doctor_pending_user_site_restores()
            assert 'UNREVIEWED' in output.getvalue() and str(quarantine) in output.getvalue()
            assert interrupted == {str(p.relative_to(site)): p.read_bytes() for p in site.rglob('*') if p.is_file()}
            with mock.patch('spendguard.platform.host_scheduler_boundary.require_host_installation_consistency'), \
                    mock.patch.object(distribution.fleet, 'registered_interpreters'), \
                    mock.patch.object(distribution.fleet, 'running_consumers'), \
                    mock.patch.object(distribution, 'resolve_distribution_target', side_effect=RuntimeError('stop')):
                distribution.distribute_fleet()
            assert distribution.review_distribution_pending_restores(resume=False) == []
        after = distribution_user_site.snapshot_distribution_artifact_tree([metadata, hook], site)
        assert before == after


if __name__ == '__main__':
    guard_pending_distribution_restore_resume()
    print('pending distribution restore resume: PASS')
