"""Prove stale and concurrent cache creation and reject tracked compiled catalogues."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-catalog-cache-coordination-")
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

CATALOG_ISOLATED_CLI_COUNT = 3
CATALOG_COVERAGE_PROBE = '''
import spendguard
import test_capability_catalog_cache_coordination as scenario
original = scenario.subprocess.Popen
class ProbeComplete(Exception):
    pass
def stop_after_first(*args, **kwargs):
    raise ProbeComplete()
def start_one(*args, **kwargs):
    scenario.subprocess.Popen = stop_after_first
    return original(*args, **kwargs)
scenario.subprocess.Popen = start_one
try:
    scenario.verify_catalog_is_shared_across_isolated_cli_processes()
except ProbeComplete:
    pass
else:
    raise AssertionError('catalog coverage probe did not reach the second launch')
'''
CATALOG_ISOLATED_CLI = r'''
import os
from pathlib import Path
import shutil
import runpy
import sys
root = Path(sys.argv[1]).resolve()
marker = Path(sys.argv[2])
for name in tuple(sys.modules):
    if name == 'spendguard' or name.startswith('spendguard.'):
        del sys.modules[name]
sys.path.insert(0, str(root / 'src'))
from spendguard.interface import capability_sqlite_compiler as compiler
original = compiler.compile_capability_sqlite
def observed_compile(*args, **kwargs):
    with marker.open('a') as stream:
        stream.write('compile\n')
    return original(*args, **kwargs)
compiler.compile_capability_sqlite = observed_compile
source_reads = []
def observe_source_reads(event, args):
    if event == 'open' and isinstance(args[0], str):
        path = Path(args[0])
        if path.is_absolute() and path.is_relative_to(root / 'src' / 'spendguard') and path.suffix in {'.py', '.json', '.jsonl', '.sql'}:
            mode = args[1]
            if mode is None or 'r' in mode:
                frame = sys._getframe()
                importing = False
                while frame:
                    if frame.f_globals.get('__name__') in ('importlib._bootstrap', 'importlib._bootstrap_external'):
                        importing = True
                    if frame.f_code is catalog.capability_read_warm_catalog.__code__:
                        if not importing:
                            source_reads.append(str(path))
                        break
                    frame = frame.f_back
if os.environ.get('CAPABILITY_TEST_TRACE'):
    from spendguard.interface import capability_catalog_connection as catalog
    if os.environ.get('CAPABILITY_TEST_INJECT_READ'):
        original_signature = catalog.capability_input_signature
        def signature_with_input_read():
            (root / 'src' / 'spendguard' / '__init__.py').read_text()
            return original_signature()
        catalog.capability_input_signature = signature_with_input_read
    sys.addaudithook(observe_source_reads)
    with catalog.open_capability_catalog():
        pass
    Path(os.environ['CAPABILITY_TEST_TRACE']).write_text('\n'.join(source_reads))
else:
    sys.argv = ['spendguard', 'status']
    runpy.run_module('spendguard', run_name='__main__')
'''


def verify_catalog_is_shared_across_isolated_cli_processes():
    import shutil
    with tempfile.TemporaryDirectory(prefix='spendguard-agent-shared-catalog-') as directory:
        root = Path(directory)
        checkout = root / 'checkout'
        checkout.mkdir()
        source = Path(__file__).resolve().parents[1]
        shutil.copytree(source / 'src', checkout / 'src', ignore=shutil.ignore_patterns('__pycache__', '*.pyc', 'capability_catalog.sqlite3'))
        shutil.copyfile(source / 'pyproject.toml', checkout / 'pyproject.toml')
        marker = root / 'compilations'
        shared_cache = root / 'catalogue'
        def launch_cli(index, trace=False, inject_read=False):
            isolated = root / str(index)
            isolated.mkdir()
            home = isolated / 'home'
            home.mkdir()
            environment = dict(os.environ, HOME=str(home), TMPDIR=str(isolated), SPENDGUARD_HOME=str(isolated / 'spendguard'), SPENDGUARD_TEST_ISOLATED='1', SPENDGUARD_CAPABILITY_CATALOG_DIR=str(shared_cache))
            # The copied checkout is modified by this scenario and is not measured source.
            environment['COVERAGE_FILE'] = str(root / '.coverage')
            if trace:
                environment['CAPABILITY_TEST_TRACE'] = str(root / 'source-reads')
            if inject_read:
                environment['CAPABILITY_TEST_INJECT_READ'] = '1'
            return subprocess.Popen([sys.executable, '-c', CATALOG_ISOLATED_CLI, str(checkout), str(marker)],
                                    cwd=isolated, env=environment, stdout=subprocess.DEVNULL)

        for index in range(CATALOG_ISOLATED_CLI_COUNT):
            assert launch_cli(index).wait() == 0
        assert marker.read_text().splitlines() == ['compile']
        children = [launch_cli(index) for index in range(CATALOG_ISOLATED_CLI_COUNT, CATALOG_ISOLATED_CLI_COUNT * 2)]
        assert all(child.wait() == 0 for child in children)
        assert marker.read_text().splitlines() == ['compile']
        for bytecode in checkout.rglob('__pycache__'):
            shutil.rmtree(bytecode)
        assert launch_cli('cold-trace', trace=True).wait() == 0
        assert not (root / 'source-reads').read_text(), (root / 'source-reads').read_text()
        subprocess.run([sys.executable, '-m', 'compileall', '-q', str(checkout / 'src')], check=True)
        assert any(checkout.rglob('*.pyc')), 'warm trace requires bytecode caches'
        assert launch_cli('warm-trace', trace=True).wait() == 0
        assert not (root / 'source-reads').read_text(), (root / 'source-reads').read_text()
        assert launch_cli('trace-negative-control', trace=True, inject_read=True).wait() == 0
        assert (root / 'source-reads').read_text(), 'tracer missed an input read inside the freshness check'
        source_input = checkout / 'src' / 'spendguard' / 'interface' / 'capability_static_declarations.py'
        source_input.write_text(source_input.read_text() + '\n# catalogue invalidation fixture\n')
        assert launch_cli(CATALOG_ISOLATED_CLI_COUNT * 2 + 1).wait() == 0
        assert marker.read_text().splitlines() == ['compile', 'compile']
        assert launch_cli(CATALOG_ISOLATED_CLI_COUNT * 2 + 2).wait() == 0
        assert marker.read_text().splitlines() == ['compile', 'compile']
        before_edit = source_input.stat()
        original = source_input.read_text()
        source_input.write_text(original.replace("catalogue invalidation fixture", "catalogue invalidation FIXTURE"))
        os.utime(source_input, ns=(before_edit.st_atime_ns, before_edit.st_mtime_ns))
        after_edit = source_input.stat()
        assert after_edit.st_size == before_edit.st_size and after_edit.st_mtime_ns == before_edit.st_mtime_ns
        if os.name == "posix" and hasattr(before_edit, "st_ctime_ns"):
            assert after_edit.st_ctime_ns != before_edit.st_ctime_ns
            assert launch_cli(CATALOG_ISOLATED_CLI_COUNT * 2 + 3).wait() == 0
            assert marker.read_text().splitlines() == ['compile', 'compile', 'compile']
            assert launch_cli(CATALOG_ISOLATED_CLI_COUNT * 2 + 4).wait() == 0
            assert marker.read_text().splitlines() == ['compile', 'compile', 'compile']
        shutil.rmtree(shared_cache)
        marker.unlink()
        children = [launch_cli(index) for index in range(CATALOG_ISOLATED_CLI_COUNT * 4, CATALOG_ISOLATED_CLI_COUNT * 5)]
        assert all(child.wait() == 0 for child in children)
        assert marker.read_text().splitlines() == ['compile']
    print('isolated sequential and concurrent CLI processes share one compilation: PASS')


def verify_isolated_catalog_audit_requires_immutable_readonly_uri():
    import sqlite3
    from spendguard.store.configuration import isolated_sqlite_audit as audit
    with tempfile.TemporaryDirectory(prefix='spendguard-agent-catalog-audit-') as directory:
        catalog = Path(directory) / (CATALOG_TEST_KEY + '.sqlite3')
        with sqlite3.connect(catalog) as connection:
            connection.execute('CREATE TABLE sample (value INTEGER)')
        with patch('spendguard.store.configuration.capability_catalog_settings.resolved_capability_catalog_directory', return_value=catalog.parent):
            readonly = f'{catalog.as_uri()}?mode=ro&immutable=1'
            assert audit.isolated_sqlite_is_readonly_capability_catalog(readonly, catalog)
            for candidate in (str(catalog), f'{catalog.as_uri()}?mode=rw&immutable=1', f'{catalog.as_uri()}?mode=ro'):
                assert not audit.isolated_sqlite_is_readonly_capability_catalog(candidate, catalog)
            assert not audit.isolated_sqlite_is_readonly_capability_catalog(readonly, catalog.parent.parent / 'other.sqlite3')
            with sqlite3.connect(readonly, uri=True) as connection:
                try:
                    connection.execute('INSERT INTO sample VALUES (1)')
                except sqlite3.OperationalError:
                    pass
                else:
                    raise AssertionError('immutable catalog accepted a write')
    print('isolated shared catalog audit accepts only immutable read-only access: PASS')


def verify_catalog_checkout_coverage_is_not_shard_input():
    from coverage import CoverageData
    source_root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(source_root))
    from scripts.test.test_dependency_recording import dependency_recording_environment
    with tempfile.TemporaryDirectory(prefix='sg-catalog-coverage-') as directory:
        record_dir = Path(directory) / 'records'
        environment = dependency_recording_environment(os.environ, record_dir)
        environment['COVERAGE_PROCESS_START'] = str(source_root / '.coveragerc')
        environment['PYTHONPATH'] = os.pathsep.join((str(source_root / 'tests'), environment['PYTHONPATH']))
        command = [sys.executable, '-c', CATALOG_COVERAGE_PROBE]
        subprocess.run(command, cwd=source_root, env=environment, check=True, stdout=subprocess.DEVNULL)
        measured = set()
        for data_file in record_dir.glob('.coverage.*'):
            data = CoverageData(basename=str(data_file))
            data.read()
            measured.update(Path(name) for name in data.measured_files())
        expected_source = source_root / 'src' / 'spendguard'
        assert any(path.is_relative_to(expected_source) for path in measured), 'real source coverage missing'
        foreign = sorted(str(path) for path in measured if not path.is_relative_to(expected_source))
        assert not foreign, f'copied checkout entered shard coverage: {foreign}'
    print('copied checkout excluded from shard coverage: PASS')


if __name__ == '__main__':
    verify_catalog_is_shared_across_isolated_cli_processes()
    verify_isolated_catalog_audit_requires_immutable_readonly_uri()
    verify_catalog_checkout_coverage_is_not_shard_input()
