"""Unproven cache consumers must be reported and never selected for deletion."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-reclaim-unreviewed-")

import json
from pathlib import Path
import tempfile
from unittest.mock import patch

from spendguard.platform.distribution_user_site import USER_SITE_RUNTIME_SETTING
from spendguard.platform.home_reclaim import _resolved_reclaim_policy, _selected_reclaim_units, reclaim_home_artifacts
from spendguard.platform.home_reclaim_scan import scan_reclaim_unreviewed_caches
from spendguard.store.configuration import CONFIG_JSON
from spendguard.store.configuration.capability_catalog_settings import CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY


def verify_reclaim_unreviewed_consumer_entries():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        catalog = home / 'catalog'
        runtimes = home / 'runtimes'
        catalog.mkdir()
        (catalog / 'older.sqlite3').write_text('cache')
        (catalog / 'current.sqlite3').write_text('cache')
        runtime = runtimes / 'older' / 'wheel'
        runtime.mkdir(parents=True)
        (runtime / 'payload').write_text('runtime')
        (home / CONFIG_JSON.name).write_text(json.dumps({'distribute': {USER_SITE_RUNTIME_SETTING: str(runtimes)}}))
        with patch.dict('os.environ', {CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY: str(catalog)}):
            counts = scan_reclaim_unreviewed_caches(home)
            assert counts == {'capability_catalog': 2, 'user_runtimes': 1}
            selected = _selected_reclaim_units(home, _resolved_reclaim_policy(home), None)
            assert not any(path in (catalog, runtimes, runtime) for paths in selected.values() for path in paths)
            with patch('spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths', return_value=set()):
                report = reclaim_home_artifacts(home=str(home), apply=True)
            assert report['unreviewed'] == counts
            assert (catalog / 'older.sqlite3').exists()
            assert (runtime / 'payload').read_text() == 'runtime'
            catalog.rename(home / 'catalog-original')
            catalog.symlink_to(home / 'catalog-original', target_is_directory=True)
            assert scan_reclaim_unreviewed_caches(home)['capability_catalog'] is None


if __name__ == '__main__':
    verify_reclaim_unreviewed_consumer_entries()
    print('unreviewed cache consumer checks passed')
