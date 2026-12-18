"""Reclaim must not inspect a catalogue belonging to another home."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-reclaim-catalog-boundary-")

from pathlib import Path
import tempfile
from unittest.mock import patch

from spendguard.interface.capability_catalog_connection import prune_cold_capability_catalogs
from spendguard.platform.home_reclaim_scan import scan_reclaim_unreviewed_caches
from spendguard.platform.home_reclaim import reclaim_home_artifacts
from spendguard.store.configuration.capability_catalog_settings import CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY


def verify_reclaim_catalog_boundary():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary) / 'home'
        external = Path(temporary) / 'external'
        home.mkdir()
        external.mkdir()
        original_stat = Path.stat

        def boundary_stat(path, *args, **kwargs):
            assert not path.is_relative_to(external), f'external catalog inspected: {path}'
            return original_stat(path, *args, **kwargs)

        with patch.dict('os.environ', {CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY: str(external)}), \
             patch.object(Path, 'stat', boundary_stat):
            assert scan_reclaim_unreviewed_caches(home)['capability_catalog'] is None
            assert prune_cold_capability_catalogs(home, max_age_days=1) == 0
            with patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value=set()):
                report = reclaim_home_artifacts(home=str(home))
            assert report['unreviewed_reasons']['capability_catalog'] == 'outside_reclaimed_home_or_symlink'
        link = home / 'catalog-link'
        link.symlink_to(external, target_is_directory=True)
        with patch.dict('os.environ', {CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY: str(link)}), \
             patch.object(Path, 'stat', boundary_stat):
            assert scan_reclaim_unreviewed_caches(home)['capability_catalog'] is None
            assert prune_cold_capability_catalogs(home, max_age_days=1) == 0


if __name__ == '__main__':
    verify_reclaim_catalog_boundary()
    print('catalog reclaim boundary passed')
