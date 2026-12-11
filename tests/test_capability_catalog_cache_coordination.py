"""Prove stale and concurrent cache creation and reject tracked compiled catalogues."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

CATALOG_COORDINATION_CHILD = '''
from pathlib import Path
import sqlite3
import sys
from spendguard.interface import capability_catalog_connection as catalog
root = Path(sys.argv[1])
catalog.capability_catalog_cache_path = lambda key: root / "cache" / (key + ".sqlite3")
def compile_once(destination, key):
    with (root / "compilations").open("a") as marker:
        marker.write("compiled\\n")
    with sqlite3.connect(destination) as connection:
        connection.execute("CREATE TABLE compile_meta (key TEXT, value TEXT)")
        connection.execute("INSERT INTO compile_meta VALUES (?, ?)", ("source_content_hash", sys.argv[2]))
catalog.capability_compile_checked_cache = compile_once
catalog.capability_cached_catalog_resource(sys.argv[2])
'''
CATALOG_COORDINATION_PROCESSES = 2
CATALOG_TEST_KEY = 'test-source-key'


def verify_capability_cache_coordination():
    with tempfile.TemporaryDirectory(prefix='spendguard-agent-cache-coordination-') as directory:
        root = Path(directory)
        cache = root / 'cache'
        cache.mkdir()
        (cache / (CATALOG_TEST_KEY + '.sqlite3')).write_bytes(b'stale catalogue')
        children = [subprocess.Popen([sys.executable, '-c', CATALOG_COORDINATION_CHILD, directory, CATALOG_TEST_KEY],
                                     env=dict(os.environ, SPENDGUARD_HOME=directory))
                    for _ in range(CATALOG_COORDINATION_PROCESSES)]
        assert all(child.wait() == 0 for child in children)
        assert (root / 'compilations').read_text().splitlines() == ['compiled']
        from spendguard.interface.capability_catalog_connection import capability_open_matching_catalog
        connection = capability_open_matching_catalog(cache / (CATALOG_TEST_KEY + '.sqlite3'), CATALOG_TEST_KEY)
        assert connection is not None
        connection.close()
        from spendguard.interface import capability_catalog_connection, capability_catalog_regeneration
        with patch.object(capability_catalog_connection, 'capability_catalog_cache_path', return_value=cache / (CATALOG_TEST_KEY + '.sqlite3')):
            with patch.object(capability_catalog_regeneration, 'regenerate_capability_sqlite', side_effect=AssertionError('unnecessary compilation')):
                capability_catalog_connection.capability_cached_catalog_resource(CATALOG_TEST_KEY)
    print('stale cache rebuilt once across concurrent processes: PASS')


def verify_no_tracked_capability_catalogue():
    tracked = subprocess.check_output(['git', 'ls-files', '-z'], cwd=Path(__file__).resolve().parents[1]).split(b'\0')
    compiled = [path.decode() for path in tracked if Path(os.fsdecode(path)).name.startswith('capability_catalog')
                and Path(os.fsdecode(path)).suffix in {'.sqlite', '.sqlite3', '.db'}]
    assert not compiled, f'tracked compiled capability catalogue: {compiled}'
    print('no tracked compiled capability catalogue: PASS')


def verify_gate_import_does_not_compile_catalogue():
    with tempfile.TemporaryDirectory(prefix='spendguard-agent-gate-import-') as directory:
        environment = dict(os.environ, SPENDGUARD_HOME=directory, HOME=directory)
        subprocess.run([sys.executable, '-c', 'import spendguard'], env=environment, check=True)
        assert not list(Path(directory).rglob('*.sqlite3'))
    print('gate import does not compile catalogue: PASS')


if __name__ == '__main__':
    verify_capability_cache_coordination()
    verify_gate_import_does_not_compile_catalogue()
    verify_no_tracked_capability_catalogue()
