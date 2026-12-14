"""Rollback restores hook and removes only RECORD-proven replacement artifacts."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-user-site-restore-v5-")
import csv
import tempfile
from pathlib import Path
from unittest import mock

from spendguard.platform import distribution_user_site as user_site


def guard_distribution_user_site_restore_snapshot():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        site = root / 'site'
        site.mkdir()
        hook = site / 'usercustomize.py'
        hook.write_bytes(b'old hook')
        old = site / 'llm_spendguard-old.dist-info'
        old.mkdir()
        (old / 'METADATA').write_text('Name: llm-spendguard\n')
        (old / 'RECORD').write_text('')
        foreign = site / '__editable__.llm_spendguard-new.pth'
        foreign.write_bytes(b'foreign pre-existing data')
        before = {str(p.relative_to(site)): p.read_bytes() for p in site.rglob('*') if p.is_file()}
        quarantine = user_site.quarantine_distribution_user_artifacts(site, [old], root / 'quarantine')
        hook.write_bytes(b'new hook')
        new = site / 'llm_spendguard-new.dist-info'
        new.mkdir()
        (new / 'METADATA').write_text('Name: llm-spendguard\n')
        pth = site / '__editable__.llm_spendguard-new.pth'
        pth.write_text('new')
        with (new / 'RECORD').open('w', newline='') as handle:
            csv.writer(handle).writerow([pth.name, '', ''])
        user_site.restore_quarantined_distribution_user_artifacts(quarantine)
        assert before == {str(p.relative_to(site)): p.read_bytes() for p in site.rglob('*') if p.is_file()}
        user_site.restore_quarantined_distribution_user_artifacts(quarantine)
        assert before == {str(p.relative_to(site)): p.read_bytes() for p in site.rglob('*') if p.is_file()}
        real_move = user_site.shutil.move
        def interrupted_move(source, destination):
            real_move(source, destination)
            raise KeyboardInterrupt()
        with mock.patch.object(user_site.shutil, 'move', side_effect=interrupted_move):
            try:
                user_site.quarantine_distribution_user_artifacts(site, [old], root / 'interrupt')
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError('interrupt was swallowed')
        assert before == {str(p.relative_to(site)): p.read_bytes() for p in site.rglob('*') if p.is_file()}


if __name__ == '__main__':
    guard_distribution_user_site_restore_snapshot()
    print('distribution user-site restore snapshot: PASS')
