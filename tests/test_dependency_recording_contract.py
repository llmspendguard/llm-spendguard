"""Pins for per-process dependency recording and descendant completeness."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-dependency-recording-contract-')
import json
import importlib.util
import os
os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
from pathlib import Path
import shutil
import subprocess
import sys
import time
sys.dont_write_bytecode = True
import tempfile

RECORDING_INITIAL_GATE_PRELOADED = "spendguard" in sys.modules
RECORDING_REPO_ROOT = Path(__file__).resolve().parent.parent
RECORDING_TEST_ROOT = RECORDING_REPO_ROOT / "tests"
RECORDING_ENV_KEY = "SPENDGUARD_TEST_DEPENDENCY_MAP"
RECORDING_FIXTURE_FILE_COUNT = 2
RECORDING_SCALE_SOURCES_PER_TEST = 100
RECORDING_EXEC_START_COUNT = 2
RECORDING_LEGACY_TEST = "tests/test_a.py"
RECORDING_LEGACY_SOURCE = "src/a.py"
RECORDING_SURVIVOR_POLL_SECONDS = 0.05
RECORDING_SURVIVOR_WAIT_SECONDS = 30
RECORDING_MULTIPROCESSING_METHODS = ("spawn", "forkserver")
RECORDING_TRUE_COMMAND = "true"
RECORDING_PROBE_FIXTURE_MODULE = "spawn_recording_fixture"
RECORDING_SCRATCH_METADATA_MARKER = "scratch"
RECORDING_ENV_SENTINEL_KEY = "RECORDING_PRIVATE_SENTINEL"
RECORDING_ENV_SENTINEL_VALUE = "private-recording-sentinel"
RECORDING_REASON_KINDS = ('Python launch without START', 'START without readable exit record',
                          'dependency coverage recorder startup failed',
                          'execution startup before sitecustomize is unverified')
sys.path.insert(0, str(RECORDING_REPO_ROOT))


RECORDING_AMBIENT_COVERAGE_KEYS = ("SPENDGUARD_COVERAGE", "SPENDGUARD_COVERAGE_HOOK",
                                   "COVERAGE_PROCESS_START", "COVERAGE_PROCESS_CONFIG", "COVERAGE_FILE")


def recording_test_environment(overrides=None):
    env = dict(os.environ)
    for key in RECORDING_AMBIENT_COVERAGE_KEYS:
        env.pop(key, None)
    env.update(overrides or {})
    return env


class RecordingContractScratchRepository:
    """Run repository-relative recorder fixtures against a disposable source copy."""

    def __enter__(self):
        self._directory = tempfile.TemporaryDirectory()
        self.root = Path(self._directory.name).resolve()
        self._modules_before = set(sys.modules)
        subprocess.run(['git', 'init', '-q'], cwd=self.root, check=True)
        shutil.copytree(RECORDING_REPO_ROOT / 'src', self.root / 'src')
        shutil.copy2(RECORDING_REPO_ROOT / 'pyproject.toml', self.root / 'pyproject.toml')
        (self.root / 'tests').mkdir()
        recorder_directory = self.root / 'scripts' / 'test'
        shutil.copytree(RECORDING_REPO_ROOT / 'scripts' / 'test', recorder_directory)
        self.recorder_directory = recorder_directory
        sys.path.insert(0, str(self.recorder_directory))
        recorder_path = recorder_directory / 'test_dependency_recording.py'
        spec = importlib.util.spec_from_file_location('recording_contract_scratch_recorder', recorder_path)
        self.recorder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.recorder)
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        sys.path.remove(str(self.recorder_directory))
        for name, module in tuple(sys.modules.items()):
            source = getattr(module, '__file__', None)
            if name not in self._modules_before and source and Path(source).is_relative_to(self.root):
                sys.modules.pop(name, None)
        self._directory.cleanup()


def recording_contract_short_temp_root():
    """Choose the shortest available system temp root for nested runner sockets."""
    roots = (Path(value).resolve() for value in tempfile._candidate_tempdir_list())
    return min((root for root in roots if root.is_dir()), key=lambda root: len(os.fsencode(root)))


def invoke_recording_probe(program, record_dir, enabled=True, *, repository=None):
    env = recording_test_environment()
    env.pop(RECORDING_ENV_KEY, None)
    if repository is not None:
        env['PYTHONPATH'] = str(repository.root / 'src')
    if enabled:
        if repository is None:
            from scripts.test.test_dependency_recording import dependency_recording_environment
        else:
            dependency_recording_environment = repository.recorder.dependency_recording_environment
        env = dependency_recording_environment(env, str(record_dir))
    result = subprocess.run([sys.executable, "-c", program], cwd=repository.root if repository else RECORDING_REPO_ROOT,
                            env=env, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def collect_recording_probe(record_dir, *, repository=None):
    if repository is None:
        from scripts.test.test_dependency_recording import merge_dependency_process_records
    else:
        merge_dependency_process_records = repository.recorder.merge_dependency_process_records
    return merge_dependency_process_records(str(record_dir))


def check_recording_aggregation_reuses_source_scopes():
    from unittest.mock import patch
    from scripts.test.test_dependency_recording import DEPENDENCY_ASYNC_CLEANUP_FILES

    with RecordingContractScratchRepository() as repository, tempfile.TemporaryDirectory(dir=repository.root) as fixture, tempfile.TemporaryDirectory() as records:
        merge_dependency_process_records = repository.recorder.merge_dependency_process_records
        source = Path(fixture) / 'scope_fixture.py'
        source.write_text('def invoked():\n    return 1\n\ndef other():\n    return 2\n')
        relative = str(source.relative_to(repository.root))
        start = {'pid': 1, 'parent_pid': 0}
        exit_record = {'pid': 1, 'paths': [relative], 'opened_paths': [], 'listed_directories': [], 'launches': [],
                       'non_python_launches': [], 'gaps': [], 'executed_lines': {relative: [1, 2]},
                       'startup_execution_gap': False}
        directory = Path(records)
        (directory / 'fixture.start.json').write_text(json.dumps(start))
        (directory / 'fixture.exit.json').write_text(json.dumps(exit_record))
        expected = merge_dependency_process_records(directory)
        assert set(expected['paths']) == {relative} | DEPENDENCY_ASYNC_CLEANUP_FILES
        assert expected['units'][relative] == ['<module>', 'invoked']
        assert expected['complete'] and not expected['reasons'] and not expected['reason_details']
        assert not expected['opened_paths'] and not expected['non_python_launches']
        original_read = Path.read_text
        reads = []

        def count_source_reads(path, *args, **kwargs):
            if path == source:
                reads.append(path)
            return original_read(path, *args, **kwargs)

        cache = {}
        with patch.object(Path, 'read_text', count_source_reads):
            for _ in range(RECORDING_FIXTURE_FILE_COUNT):
                assert merge_dependency_process_records(directory, source_scope_cache=cache) == expected
        assert len(reads) == 1, reads


def check_recording_aggregation_full_suite_scale():
    from scripts.test.chunked_suite import _test_files
    from scripts.test.test_dependency_recording import DEPENDENCY_ASYNC_CLEANUP_FILES

    with RecordingContractScratchRepository() as repository, tempfile.TemporaryDirectory(dir=repository.root) as fixture, tempfile.TemporaryDirectory() as records:
        merge_dependency_process_records = repository.recorder.merge_dependency_process_records
        root = Path(fixture)
        paths = []
        for index in range(RECORDING_SCALE_SOURCES_PER_TEST):
            source = root / f'scope_{index}.py'
            source.write_text(f'def scope_{index}():\n    return {index}\n')
            paths.append(str(source.relative_to(repository.root)))
        execution = {path: [1, 2] for path in paths}
        directories = []
        for index, _ in enumerate(_test_files()):
            directory = Path(records) / str(index)
            directory.mkdir()
            pid = index + 1
            (directory / 'process.start.json').write_text(json.dumps({'pid': pid, 'parent_pid': 0}))
            (directory / 'process.exit.json').write_text(json.dumps({
                'pid': pid, 'paths': paths, 'opened_paths': [], 'listed_directories': [], 'launches': [], 'non_python_launches': [],
                'gaps': [], 'executed_lines': execution, 'startup_execution_gap': False,
            }))
            directories.append(directory)
        cache = {}
        started = time.perf_counter()
        for directory in directories:
            result = merge_dependency_process_records(directory, source_scope_cache=cache)
            assert result['complete'] and len(result['units']) == len(paths) + len(DEPENDENCY_ASYNC_CLEANUP_FILES), result
        elapsed = time.perf_counter() - started
        assert len(cache['sources']) == len(paths) + len(DEPENDENCY_ASYNC_CLEANUP_FILES)
        assert len(cache['scopes']) == len(paths)
        print(f'aggregation scale: {len(directories)} records, {len(paths)} sources per record, '
              f'{len(cache["scopes"])} source parses, {elapsed:.3f}s')


def assert_recording_probe_has_no_unexpected_gaps(evidence):
    assert evidence["complete"] or all("startup" in reason for reason in evidence["reasons"]), evidence


def check_recorded_lazy_and_data_dependencies():
    with RecordingContractScratchRepository() as repository, tempfile.TemporaryDirectory(dir=repository.root) as fixture, tempfile.TemporaryDirectory() as records:
        root = Path(fixture)
        module = root / "lazy_recording_fixture.py"
        data = root / "recording_fixture.json"
        module.write_text("VALUE = 1\n")
        data.write_text("{}\n")
        program = (f"import sys; sys.path.insert(0, {str(root)!r}); "
                   f"import lazy_recording_fixture; open({str(data)!r}).read(); "
                   f"open({str(Path(records) / 'outside.json')!r}, 'w').write('{{}}')")
        invoke_recording_probe(program, records, repository=repository)
        evidence = collect_recording_probe(records, repository=repository)
        expected = {str(module.relative_to(repository.root)), str(data.relative_to(repository.root))}
        assert expected <= set(evidence["paths"]), evidence
        assert str(data.relative_to(repository.root)) in evidence["opened_paths"]
        assert all(not Path(path).is_absolute() and not path.startswith("../") for path in evidence["paths"])
        assert_recording_probe_has_no_unexpected_gaps(evidence)


def check_recorded_python_descendant_dependencies():
    with RecordingContractScratchRepository() as repository, tempfile.TemporaryDirectory(dir=repository.root) as fixture, tempfile.TemporaryDirectory() as records:
        module = Path(fixture) / "child_recording_fixture.py"
        module.write_text("VALUE = 1\n")
        child = f"import sys; sys.path.insert(0, {fixture!r}); import child_recording_fixture"
        program = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}], check=True)"
        invoke_recording_probe(program, records, repository=repository)
        evidence = collect_recording_probe(records, repository=repository)
        assert str(module.relative_to(repository.root)) in evidence["paths"], evidence
        assert_recording_probe_has_no_unexpected_gaps(evidence)


def check_recorded_child_function_execution():
    with RecordingContractScratchRepository() as repository, tempfile.TemporaryDirectory(dir=repository.root) as fixture, tempfile.TemporaryDirectory() as records:
        module = Path(fixture) / "child_function_recording_fixture.py"
        module.write_text("def called():\n    return 1\n\ndef sibling():\n    return 2\n")
        child = f"import sys; sys.path.insert(0, {fixture!r}); import child_function_recording_fixture as m; m.called()"
        program = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}], check=True)"
        invoke_recording_probe(program, records, repository=repository)
        evidence = collect_recording_probe(records, repository=repository)
        units = evidence["units"][str(module.relative_to(repository.root))]
        assert "called" in units and "sibling" not in units, evidence
        assert_recording_probe_has_no_unexpected_gaps(evidence)


def check_recorded_gate_startup_execution():
    if not RECORDING_INITIAL_GATE_PRELOADED:
        return
    with tempfile.TemporaryDirectory() as records:
        invoke_recording_probe("pass", records)
        evidence = collect_recording_probe(records)
        import spendguard
        path = str(Path(spendguard.__file__).relative_to(RECORDING_REPO_ROOT))
        assert "<module>" in evidence["units"].get(path, []), evidence
        assert evidence["complete"], evidence


def check_reinvoked_recording_shim_is_incomplete():
    if not RECORDING_INITIAL_GATE_PRELOADED:
        return
    from scripts.test.test_dependency_recording import dependency_recording_environment
    with tempfile.TemporaryDirectory() as records:
        env = dependency_recording_environment(recording_test_environment(), records)
        program = ("import runpy; "
                   f"runpy.run_path({str(Path(records) / 'sitecustomize.py')!r})")
        subprocess.run([sys.executable, '-c', program], env=env, check=True)
        evidence = collect_recording_probe(records)
        assert not evidence["complete"] and any("startup" in reason for reason in evidence["reasons"]), evidence


def check_untracked_prestartup_execution_is_incomplete():
    import sysconfig
    with RecordingContractScratchRepository() as repository, tempfile.TemporaryDirectory(dir=repository.root) as fixture, tempfile.TemporaryDirectory() as records:
        module = Path(fixture) / "prestartup_execution_fixture.py"
        module.write_text("VALUE = 1\n")
        env = repository.recorder.dependency_recording_environment(
            recording_test_environment({'PYTHONPATH': str(repository.root / 'src')}), records)
        env.pop("COVERAGE_PROCESS_START", None)
        env.pop("COVERAGE_PROCESS_CONFIG", None)
        env["GATE_DISABLE"] = "1"
        program = (f"import sys; sys.path.insert(0, {fixture!r}); import prestartup_execution_fixture; "
                   "del sys.modules['prestartup_execution_fixture']; "
                   "assert 'spendguard' not in sys.modules; "
                   f"sys.path.insert(0, {sysconfig.get_paths()['purelib']!r}); "
                   f"import runpy; runpy.run_path({str(Path(records) / 'sitecustomize.py')!r})")
        subprocess.run([sys.executable, "-S", "-c", program], env=env, check=True)
        evidence = collect_recording_probe(records)
        assert not evidence["complete"] and any("startup" in reason for reason in evidence["reasons"]), evidence


def check_recording_keeps_default_coverage_sqlite_exemption():
    from scripts.test.test_dependency_recording import dependency_recording_environment
    with tempfile.TemporaryDirectory() as records:
        env = dependency_recording_environment({**recording_test_environment(), "COVERAGE_FILE": "other",
                                                "PYTHONDONTWRITEBYTECODE": "0"}, records)
        assert "COVERAGE_FILE" not in env, env["COVERAGE_FILE"]
        assert env["PYTHONDONTWRITEBYTECODE"] == "1"


def check_recording_overrides_inherited_coverage_config():
    from scripts.test.test_dependency_recording import dependency_recording_environment
    with tempfile.TemporaryDirectory() as records:
        env = dependency_recording_environment({**recording_test_environment(), "COVERAGE_PROCESS_CONFIG": "invalid"}, records)
        assert "COVERAGE_PROCESS_CONFIG" not in env


def check_dependency_paths_reuse_interpreter_roots():
    from unittest.mock import patch
    from scripts.test import test_dependency_recording as recorder
    original_resolve = Path.resolve
    roots = {Path(sys.prefix), Path(sys.base_prefix)}
    root_resolutions = []

    def count_interpreter_root_resolutions(path, *args, **kwargs):
        if path in roots:
            root_resolutions.append(path)
        return original_resolve(path, *args, **kwargs)

    with patch.object(Path, "resolve", count_interpreter_root_resolutions):
        assert recorder.dependency_repository_path(__file__) == str(Path(__file__).relative_to(RECORDING_REPO_ROOT))
        assert recorder.dependency_repository_path(__file__) is not None
    assert not root_resolutions, root_resolutions


def check_missing_execution_record_is_incomplete():
    with tempfile.TemporaryDirectory() as records:
        invoke_recording_probe("pass", records)
        for path in Path(records).glob("*.exit.json"):
            record = json.loads(path.read_text())
            record.pop("executed_lines", None)
            path.write_text(json.dumps(record))
        evidence = collect_recording_probe(records)
        assert not evidence["complete"] and any("execution" in reason for reason in evidence["reasons"]), evidence


def discard_recorded_journals(records):
    """Leave only START records, as a process does whose journal could not be written."""
    from scripts.test.dependency_process_journal import DEPENDENCY_JOURNAL_SUFFIX
    journals = list(Path(records).glob('*' + DEPENDENCY_JOURNAL_SUFFIX))
    assert journals
    for journal in journals:
        journal.unlink()


def assert_unfinished_process_needs_its_journal(program, records):
    """A process without an exit record is complete with its journal and incomplete without it."""
    invoke_recording_probe(program, records)
    assert_recording_probe_has_no_unexpected_gaps(collect_recording_probe(records))
    discard_recorded_journals(records)
    evidence = collect_recording_probe(records)
    assert not evidence["complete"] and evidence["reasons"], evidence


def check_recorded_abrupt_exit_needs_its_journal():
    with tempfile.TemporaryDirectory() as records:
        assert_unfinished_process_needs_its_journal(
            "import subprocess, sys; subprocess.run([sys.executable, '-c', 'import os; os._exit(0)'], check=True)", records)


def check_recorded_fork_descendant_dependencies():
    with RecordingContractScratchRepository() as repository, tempfile.TemporaryDirectory(dir=repository.root) as fixture, tempfile.TemporaryDirectory() as records:
        module = Path(fixture) / "fork_recording_fixture.py"
        module.write_text("VALUE = 1\n")
        program = ("import os, sys\n"
                   "pid = os.fork()\n"
                   "if not pid:\n"
                   f" sys.path.insert(0, {fixture!r})\n"
                   " import fork_recording_fixture\n"
                   " sys.exit(0)\n"
                   "os.waitpid(pid, 0)\n")
        invoke_recording_probe(program, records, repository=repository)
        evidence = collect_recording_probe(records, repository=repository)
        assert str(module.relative_to(repository.root)) in evidence["paths"], evidence
        assert_recording_probe_has_no_unexpected_gaps(evidence)


def check_multiprocessing_child_without_recorder_environment_is_recorded():
    from scripts.test.test_dependency_recording import DEPENDENCY_PROCESS_DIR_ENV
    for method in RECORDING_MULTIPROCESSING_METHODS:
        with tempfile.TemporaryDirectory() as records:
            program = ("import multiprocessing, os\n"
                       f"os.environ.pop({DEPENDENCY_PROCESS_DIR_ENV!r}, None)\n"
                       f"child = multiprocessing.get_context({method!r}).Process(target=os.getpid)\n"
                       "child.start()\nchild.join()\nassert child.exitcode == 0\n")
            invoke_recording_probe(program, records)
            evidence = collect_recording_probe(records)
            assert_recording_probe_has_no_unexpected_gaps(evidence)


def check_recorded_multiprocessing_spawn_descendant_dependencies():
    with RecordingContractScratchRepository() as repository, tempfile.TemporaryDirectory(dir=repository.root) as fixture, tempfile.TemporaryDirectory() as records:
        module = Path(fixture) / (RECORDING_PROBE_FIXTURE_MODULE + ".py")
        module.write_text("VALUE = 1\n")
        program = ("import importlib, multiprocessing, sys\n"
                   f"sys.path.insert(0, {fixture!r})\n"
                   "child = multiprocessing.get_context('spawn').Process("
                   f"target=importlib.import_module, args=({RECORDING_PROBE_FIXTURE_MODULE!r},))\n"
                   "child.start()\nchild.join()\nassert child.exitcode == 0\n")
        invoke_recording_probe(program, records, repository=repository)
        evidence = collect_recording_probe(records, repository=repository)
        assert str(module.relative_to(repository.root)) in evidence["paths"], evidence
        assert_recording_probe_has_no_unexpected_gaps(evidence)


def check_parent_launch_entries_match_started_children():
    from scripts.test.test_dependency_recording import DEPENDENCY_EXIT_SUFFIX, DEPENDENCY_START_SUFFIX
    python_code = "import os, sys\nprint(os.getpid(), flush=True)\n"
    fork_code = "pid = os.fork()\nif not pid: sys.exit(0)\nos.waitpid(pid, 0)\n"
    pass_argv = "[sys.executable, '-c', 'pass']"
    methods = (
        ("subprocess", "import subprocess\nsubprocess.run(" + pass_argv + ", check=True)\n", 0),
        ("subprocess reimport", "sys.modules.pop('subprocess', None)\nimport subprocess\nsubprocess.run(" + pass_argv + ", check=True)\n", 0),
        ("posix_spawn", "pid = os.posix_spawn(sys.executable, " + pass_argv + ", os.environ)\nos.waitpid(pid, 0)\n", 0),
        ("fork", fork_code, 0),
        ("forkpty", "pid, fd = os.forkpty()\nif not pid: sys.exit(0)\nos.waitpid(pid, 0)\nos.close(fd)\n", 0),
        ("fork_exec", "import multiprocessing.util\npid = multiprocessing.util.spawnv_passfds(os.fsencode(sys.executable), " + pass_argv + ", [])\nos.waitpid(pid, 0)\n", 0),
        ("multiprocessing spawn", "import multiprocessing\nchild = multiprocessing.get_context('spawn').Process(target=os.getpid)\nchild.start()\nchild.join()\nassert child.exitcode == 0\n", 0),
        ("multiprocessing forkserver", "import multiprocessing\nchild = multiprocessing.get_context('forkserver').Process(target=os.getpid)\nchild.start()\nchild.join()\nassert child.exitcode == 0\n", 0),
        ("non-Python fork_exec", f"import multiprocessing.util, shutil\ncommand = shutil.which({RECORDING_TRUE_COMMAND!r})\nassert command\npid = multiprocessing.util.spawnv_passfds(os.fsencode(command), [command], [])\nos.waitpid(pid, 0)\n", 1),
        ("system", f"import shutil\ncommand = shutil.which({RECORDING_TRUE_COMMAND!r})\nassert command\nassert os.system(command) == 0\n", 1),
    )
    for name, operation, expected_non_python in methods:
        with tempfile.TemporaryDirectory() as records:
            output = invoke_recording_probe(python_code + operation, records)
            parent_pid = int(output)
            starts = [json.loads(path.read_text()) for path in Path(records).glob("*" + DEPENDENCY_START_SUFFIX)]
            exits = [json.loads(path.read_text()) for path in Path(records).glob("*" + DEPENDENCY_EXIT_SUFFIX)]
            parent_records = [record for record in exits if record["pid"] == parent_pid]
            assert len(parent_records) == 1, (name, parent_records)
            parent = parent_records[0]
            started_children = sum(record["parent_pid"] == parent_pid for record in starts)
            if not expected_non_python:
                assert started_children > 0, (name, starts)
            assert len(parent["launches"]) == started_children, (name, parent["launches"], started_children)
            assert len(parent["non_python_launches"]) == expected_non_python, (name, parent["non_python_launches"])


def check_recorded_abrupt_fork_needs_its_journal():
    with tempfile.TemporaryDirectory() as records:
        assert_unfinished_process_needs_its_journal(
            "import os\npid = os.fork()\nif not pid: os._exit(0)\nos.waitpid(pid, 0)\n", records)


def check_uninstrumented_posix_spawn_is_incomplete():
    with tempfile.TemporaryDirectory() as records:
        program = ("import os, sys\n"
                   "pid = os.posix_spawn(sys.executable, [sys.executable, '-S', '-c', 'pass'], os.environ)\n"
                   "os.waitpid(pid, 0)\n")
        invoke_recording_probe(program, records)
        evidence = collect_recording_probe(records)
        assert not evidence["complete"] and evidence["reasons"], evidence


def check_exec_without_exit_is_incomplete():
    with tempfile.TemporaryDirectory() as records:
        program = "import os, sys; os.execv(sys.executable, [sys.executable, '-S', '-c', 'pass'])"
        invoke_recording_probe(program, records)
        evidence = collect_recording_probe(records)
        assert not evidence["complete"] and evidence["reasons"], evidence


def check_missing_process_record_is_incomplete():
    with tempfile.TemporaryDirectory() as records:
        evidence = collect_recording_probe(records)
        assert not evidence["complete"] and evidence["reasons"], evidence


def check_killed_python_child_needs_its_journal():
    with tempfile.TemporaryDirectory() as records:
        child = "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"
        assert_unfinished_process_needs_its_journal(
            "import signal, subprocess, sys\n"
            f"child = subprocess.run([sys.executable, '-c', {child!r}])\n"
            "assert child.returncode == -signal.SIGKILL\n", records)


def check_recorded_uninstrumented_python_is_incomplete():
    # A program read from standard input is one of the launches that stay unobserved.
    with tempfile.TemporaryDirectory() as records:
        program = "import subprocess, sys; subprocess.run([sys.executable, '-S', '-'], stdin=subprocess.DEVNULL, check=True)"
        invoke_recording_probe(program, records)
        evidence = collect_recording_probe(records)
        assert not evidence["complete"] and evidence["reasons"], evidence


def check_isolated_launch_reason_identifies_invocation():
    # A program read from standard input is one of the launches that stay unobserved.
    with tempfile.TemporaryDirectory() as records:
        program = "import subprocess, sys; subprocess.run([sys.executable, '-I', '-S', '-'], stdin=subprocess.DEVNULL, check=True)"
        invoke_recording_probe(program, records)
        evidence = collect_recording_probe(records)
        reason = next(reason for reason in evidence['reasons'] if reason.startswith('Python launch without START'))
        for expected in ('subprocess.Popen', '-I', '-S', 'isolated', 'no_site', 'pythonpath', 'recorder'):
            assert expected in reason, reason
        from scripts.test.test_dependency_recording import DEPENDENCY_EXIT_SUFFIX
        exits = [json.loads(path.read_text()) for path in Path(records).glob('*' + DEPENDENCY_EXIT_SUFFIX)]
        launch = next(item for record in exits for item in record['launches']
                      if isinstance(item, dict) and item['kind'] == 'subprocess.Popen')
        assert launch['argv'] == [sys.executable, '-I', '-S', '-'], launch
        assert launch['pythonpath_shim'] is True and launch['recorder_environment'] is True, launch
        assert '"isolated": true' in reason and '"no_site": true' in reason, reason


def check_recorded_identity_matches_child_observations():
    from scripts.test.test_dependency_recording import DEPENDENCY_IDENTITY_FLAGS, DEPENDENCY_START_SUFFIX
    program = ("import json, os, sys; "
               "print(json.dumps({'pid': os.getpid(), 'interpreter': sys.executable, 'argv': sys.orig_argv, "
               "'prefix': sys.prefix, 'base_prefix': sys.base_prefix, "
               f"'flags': {{name: getattr(sys.flags, name) for name in {DEPENDENCY_IDENTITY_FLAGS!r}}}}}))")
    with tempfile.TemporaryDirectory() as records:
        actual = json.loads(invoke_recording_probe(program, records))
        starts = [json.loads(path.read_text()) for path in Path(records).glob('*' + DEPENDENCY_START_SUFFIX)]
        recorded = next(start for start in starts if start['pid'] == actual.pop('pid'))
        assert recorded['identity'] == actual, (recorded, actual)


def check_legacy_written_map_preserves_selection():
    from scripts.test.shadow_test_selection import shadow_policy_selection
    test = RECORDING_LEGACY_TEST
    source = RECORDING_LEGACY_SOURCE
    previous = {'tests': {test: {'paths': [source], 'opened_paths': [],
                                'units': {source: ['f']}, 'complete': True, 'reasons': [],
                                'non_python_launches': 0}}}
    old = {source: 'def f():\n    return 1\n'}
    new = {source: 'def f():\n    return 2\n'}
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'map.json'
        path.write_text(json.dumps(previous))
        loaded = json.loads(path.read_text())
        selected = shadow_policy_selection(loaded, {test}, old, new, {source})
        assert selected['conservative'] == selected['narrow'] == {test}, selected


def check_indistinguishable_launches_remain_unattributed():
    # A program read from standard input is one of the launches that stay unobserved.
    from scripts.test.test_dependency_recording import dependency_structured_reasons
    program = ("import subprocess, sys; "
               "subprocess.run([sys.executable, '-I', '-', 'first'], stdin=subprocess.DEVNULL, check=True); "
               "subprocess.run([sys.executable, '-I', '-', 'second'], stdin=subprocess.DEVNULL, check=True)")
    with tempfile.TemporaryDirectory() as records:
        invoke_recording_probe(program, records)
        reasons = dependency_structured_reasons(collect_recording_probe(records))
        reason = next(item for item in reasons if item['kind'] == 'Python launch without START')
        arguments = [entry['argv'] for entry in reason['detail']['launches'] if isinstance(entry, dict)]
        assert any('first' in argv for argv in arguments) and any('second' in argv for argv in arguments)
        assert not any('matched_child' in entry for entry in reason['detail']['launches'])


def check_unreadable_identity_does_not_prevent_start():
    program = """import os, sys
recorder = sys.modules['spendguard_test_dependency_startup']
original = recorder.dependency_identity_read
def failing_reader(name):
    if name == 'argv': raise RuntimeError('forced identity failure')
    if name == 'flags.safe_path': raise AttributeError('older interpreter')
    return original(name)
recorder.dependency_identity_read = failing_reader
pid = os.fork()
if not pid:
    sys.exit(0)
os.waitpid(pid, 0)
print(pid)
"""
    with tempfile.TemporaryDirectory() as records:
        pid = int(invoke_recording_probe(program, records))
        from scripts.test.test_dependency_recording import DEPENDENCY_START_SUFFIX
        starts = [json.loads(path.read_text()) for path in Path(records).glob('*' + DEPENDENCY_START_SUFFIX)]
        child = next(start for start in starts if start['pid'] == pid)
        assert child['identity']['argv'] == 'unavailable: argv: RuntimeError', child
        assert child['identity']['flags']['safe_path'] == 'unavailable: flags.safe_path: AttributeError', child
        collect_recording_probe(records)


def check_recorded_launch_diagnostics_do_not_change_failures():
    program = """import json, os, subprocess, sys
class BadPath(os.PathLike):
    def __fspath__(self): raise RuntimeError('argv path failed')
class BadEnvironment(dict):
    def items(self): raise RuntimeError('environment iteration failed')
results = []
for args, env in (([sys.executable, BadPath()], None), ([sys.executable, '-c', 'pass'], BadEnvironment())):
    try: subprocess.run(args, env=env, check=True)
    except BaseException as error: results.append([type(error).__name__, str(error)])
print(json.dumps(results))
"""
    with tempfile.TemporaryDirectory() as records:
        baseline = invoke_recording_probe(program, records, enabled=False)
        recorded = invoke_recording_probe(program, records)
        assert json.loads(recorded) == json.loads(baseline), (baseline, recorded)
        from scripts.test.test_dependency_recording import DEPENDENCY_EXIT_SUFFIX
        exits = [json.loads(path.read_text()) for path in Path(records).glob('*' + DEPENDENCY_EXIT_SUFFIX)]
        launches = [launch for record in exits for launch in record['launches']]
        assert any('unavailable: argv:' in str(launch['argv']) for launch in launches), launches
        assert any('unavailable: environment:' in str(launch['pythonpath_shim']) for launch in launches), launches
        collect_recording_probe(records)


def check_recorded_interpreter_option_grammar():
    # A program read from standard input is one of the launches that stay unobserved.
    from scripts.test.test_dependency_recording import dependency_launch_flags
    forms = (
        (['python', '-X', 'dev', '-I', '-c', 'pass'], True),
        (['python', '-W', 'error', '-I', '-c', 'pass'], True),
        (['python', '-IS', '-c', 'pass'], True),
        (['python', '--', '-I'], False),
        (['python', 'script', '-I'], False),
        (['python', '-c', 'pass', '-I'], False),
        (['python', '-m', 'module', '-I'], False),
    )
    for argv, isolated in forms:
        assert dependency_launch_flags(argv)['isolated'] is isolated, argv
    assert dependency_launch_flags(['python', '--unsupported-option']) == 'unknown'
    with tempfile.TemporaryDirectory() as records:
        program = ("import subprocess, sys; "
                   "subprocess.run([sys.executable, '-X', 'dev', '-I', '-'], stdin=subprocess.DEVNULL, check=True)")
        invoke_recording_probe(program, records)
        evidence = collect_recording_probe(records)
        reason = next(item for item in evidence['reasons'] if item.startswith('Python launch without START'))
        assert '"isolated": true' in reason, reason


def check_killed_start_reason_identifies_interpreter():
    with tempfile.TemporaryDirectory() as records:
        child = 'import os, signal; os.kill(os.getpid(), signal.SIGKILL)'
        program = f'import subprocess, sys; subprocess.run([sys.executable, "-c", {child!r}])'
        invoke_recording_probe(program, records)
        discard_recorded_journals(records)
        evidence = collect_recording_probe(records)
        reason = next(reason for reason in evidence['reasons'] if reason.startswith('START without readable exit record'))
        assert sys.executable in reason and child in reason, reason


def check_launch_environment_presence_is_reported_without_values():
    # A program read from standard input is one of the launches that stay unobserved.
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as records:
        program = ("import os, subprocess, sys; env = dict(os.environ); "
                   "env.pop('PYTHONPATH', None); env.pop('SPENDGUARD_TEST_DEPENDENCY_PROCESS_DIR', None); "
                   "subprocess.run([sys.executable, '-S', '-'], env=env, stdin=subprocess.DEVNULL, check=True)")
        with patch.dict(os.environ, {RECORDING_ENV_SENTINEL_KEY: RECORDING_ENV_SENTINEL_VALUE}):
            invoke_recording_probe(program, records)
        evidence = collect_recording_probe(records)
        reason = next(reason for reason in evidence['reasons'] if reason.startswith('Python launch without START'))
        assert '"pythonpath_shim": false' in reason and '"recorder_environment": false' in reason, reason
        assert all(RECORDING_ENV_SENTINEL_VALUE not in path.read_text()
                   for path in Path(records).glob('*.json'))


def check_exec_start_reason_identifies_replaced_image():
    with tempfile.TemporaryDirectory() as records:
        invoke_recording_probe("import os, sys; os.execv(sys.executable, [sys.executable, '-c', 'pass'])", records)
        discard_recorded_journals(records)
        evidence = collect_recording_probe(records)
        reason = next(reason for reason in evidence['reasons'] if reason.startswith('START without readable exit record'))
        assert f'"pid_start_count": {RECORDING_EXEC_START_COUNT}' in reason, reason


def check_recorded_pid_start_count_states_observation():
    with tempfile.TemporaryDirectory() as records:
        invoke_recording_probe("import os, sys; os.execv(sys.executable, [sys.executable, '-c', 'pass'])", records)
        discard_recorded_journals(records)
        evidence = collect_recording_probe(records)
        reason = next(item for item in evidence['reasons'] if item.startswith('START without readable exit record'))
        assert json.loads(reason.split(' :: ', 1)[1])['pid_start_count'] == RECORDING_EXEC_START_COUNT, reason
        assert 'started again' not in reason, reason


def check_recorded_reason_detail_json_round_trip():
    # A program read from standard input is one of the launches that stay unobserved.
    from scripts.test.test_dependency_recording import dependency_structured_reasons, DEPENDENCY_DETAIL_SEPARATOR
    argument = "quote '] [\" mixed"
    with tempfile.TemporaryDirectory() as records:
        program = ("import subprocess, sys; "
                   f"subprocess.run([sys.executable, '-I', '-', {argument!r}], stdin=subprocess.DEVNULL, check=True)")
        invoke_recording_probe(program, records)
        evidence = collect_recording_probe(records)
        reason = next(item for item in evidence['reasons'] if item.startswith('Python launch without START'))
        detail = json.loads(reason.split(DEPENDENCY_DETAIL_SEPARATOR, 1)[1])
        structured = dependency_structured_reasons(evidence)
        entry = next(item for item in structured if item['kind'] == 'Python launch without START')
        assert entry['detail'] == detail
        assert any(argument in launch['argv'] for launch in detail['launches'] if isinstance(launch, dict))
        assert json.loads(json.dumps(structured)) == structured


def check_startup_failure_reason_identifies_interpreter():
    from scripts.test.test_dependency_recording import dependency_recording_environment
    with tempfile.TemporaryDirectory() as records:
        env = dependency_recording_environment(recording_test_environment(), records)
        program = f"import runpy; runpy.run_path({str(Path(records) / 'sitecustomize.py')!r})"
        subprocess.run([sys.executable, '-S', '-c', program], env=env, check=True, capture_output=True)
        evidence = collect_recording_probe(records)
        reason = next(reason for reason in evidence['reasons'] if reason.startswith('dependency coverage recorder startup failed'))
        assert sys.executable in reason and '-S' in reason and 'no_site' in reason, reason
        failure = next(Path(records).glob('*.startup-error.json'))
        error = json.loads(failure.read_text())['error']
        assert reason.startswith(f'dependency coverage recorder startup failed {failure.name}: {error} :: '), reason


def check_python_named_noninterpreter_is_not_a_descendant_gap():
    with tempfile.TemporaryDirectory() as fixture, tempfile.TemporaryDirectory() as records:
        executable = Path(fixture) / "python_named_noninterpreter"
        executable.symlink_to(shutil.which("true"))
        program = ("import os, subprocess\n"
                   f"os.environ['PATH'] = {fixture!r} + os.pathsep + os.environ.get('PATH', '')\n"
                   f"subprocess.run([{executable.name!r}], check=True)\n")
        invoke_recording_probe(program, records)
        evidence = collect_recording_probe(records)
        assert_recording_probe_has_no_unexpected_gaps(evidence)


def check_path_resolved_interpreter_is_accounted():
    # A program read from standard input is one of the launches that stay unobserved.
    with tempfile.TemporaryDirectory() as fixture, tempfile.TemporaryDirectory() as records:
        executable = Path(fixture) / "interpreter_alias"
        executable.symlink_to(sys.executable)
        program = ("import os, subprocess\n"
                   f"os.environ['PATH'] = {fixture!r} + os.pathsep + os.environ.get('PATH', '')\n"
                   f"subprocess.run([{executable.name!r}, '-S', '-'], stdin=subprocess.DEVNULL, check=True)\n")
        invoke_recording_probe(program, records)
        evidence = collect_recording_probe(records)
        assert not evidence["complete"] and evidence["reasons"], evidence


def check_recording_preserves_interpreter_mode():
    # Compare the same descendant with recording off and on in whichever mode invokes this test.
    child = ("import json, sys; hook = getattr(sys.modules.get('sitecustomize'), '__file__', None); "
             "loaded = 'spendguard' in sys.modules; "
             "import spendguard; "
             "exec('try:\\n spendguard.require()\\n enforcing = True\\nexcept Exception:\\n enforcing = False'); "
             "print(json.dumps([loaded, enforcing, hook]))")
    program = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}], check=True)"
    with tempfile.TemporaryDirectory() as records:
        baseline = json.loads(invoke_recording_probe(program, records, enabled=False))
        assert not list(Path(records).iterdir()), "recording off wrote files"
        observed = json.loads(invoke_recording_probe(program, records))
        assert observed == baseline, (baseline, observed)
        assert baseline[0] == RECORDING_INITIAL_GATE_PRELOADED, baseline
        if RECORDING_INITIAL_GATE_PRELOADED:
            assert baseline[1], baseline
        assert_recording_probe_has_no_unexpected_gaps(collect_recording_probe(records))


def check_recording_disabled_has_no_startup_change():
    with tempfile.TemporaryDirectory() as records:
        program = "import json, sys; print(json.dumps(sys.path))"
        first = invoke_recording_probe(program, records, enabled=False)
        second = invoke_recording_probe(program, records, enabled=False)
        assert json.loads(first) == json.loads(second)
        assert not list(Path(records).iterdir()), "recording off wrote files"


def check_chunked_runner_merges_dependency_map():
    from unittest.mock import patch
    from scripts.test import chunked_suite

    import coverage
    outer_tracer = coverage.Coverage.current()
    with (RecordingContractScratchRepository() as repository,
          tempfile.TemporaryDirectory(dir=repository.root / "tests") as fixture,
          tempfile.TemporaryDirectory() as scratch,
          tempfile.TemporaryDirectory(dir=recording_contract_short_temp_root()) as gate_root):
        test_root = repository.root / "tests"
        scripts = [Path(fixture) / f"test_runner_recording_fixture_{index}.py" for index in range(RECORDING_FIXTURE_FILE_COUNT)]
        for script in scripts:
            script.write_text("open(__file__).read()\n")
        map_path = Path(scratch) / "map.json"
        isolated_env = {RECORDING_ENV_KEY: str(map_path),
                        chunked_suite.HOST_TEST_POOL_OVERRIDE_ENV: str(Path(scratch) / "slots"),
                        chunked_suite.GATE_RUNNER_TMPDIR_BASE_ENV: gate_root}
        with (patch.dict(os.environ, recording_test_environment(isolated_env), clear=True),
              patch.dict(sys.modules, {"test_dependency_recording": repository.recorder}),
              patch.object(chunked_suite, "REPO", str(repository.root)),
              patch.object(chunked_suite, "TESTS", str(test_root)),
              patch.object(subprocess, "check_output", side_effect=lambda *args, **kwargs:
                           RECORDING_SCRATCH_METADATA_MARKER if kwargs.get("text") else b""),
              patch.object(chunked_suite, "GATE_SHORT_TMPDIR_BASE", gate_root),
              patch.object(chunked_suite, "_test_files", return_value=[str(script) for script in scripts]),
              patch.object(chunked_suite, "defined_case_reachability_failures", return_value={}),
              patch.object(chunked_suite, "measure_isolated_runner_budget_scale", return_value=(None, 1))):
            assert all(key not in os.environ for key in RECORDING_AMBIENT_COVERAGE_KEYS)
            assert chunked_suite.main(["--chunk", "1/1"]) == 0
        assert coverage.Coverage.current() is outer_tracer
        evidence = json.loads(map_path.read_text())
        for script in scripts:
            relative = str(script.relative_to(repository.root))
            assert relative in evidence["tests"], evidence
            assert relative in evidence["tests"][relative]["paths"], evidence
            assert_recording_probe_has_no_unexpected_gaps(evidence["tests"][relative])
        assert evidence["commit"] and isinstance(evidence["dirty"], bool), evidence


def check_nested_runner_retains_outer_dependency_records():
    from unittest.mock import patch
    from scripts.test import chunked_suite

    with (RecordingContractScratchRepository() as repository,
          tempfile.TemporaryDirectory(dir=repository.root / "tests") as fixture,
          tempfile.TemporaryDirectory() as scratch,
          tempfile.TemporaryDirectory(dir=recording_contract_short_temp_root()) as gate_root):
        test_root = repository.root / "tests"
        root = Path(fixture)
        nested_script = root / "test_nested_recorded_child.py"
        dependency = root / "nested_runner_recording_fixture.py"
        outer_script = root / "test_nested_recorded_runner.py"
        dependency.write_text("VALUE = 1\n")
        nested_script.write_text(f"import sys; sys.path.insert(0, {fixture!r}); __import__('nested_runner_recording_fixture')\n")
        outer_script.write_text(
            "import sys\n"
            f"sys.path.insert(0, {str(RECORDING_REPO_ROOT)!r})\n"
            "from unittest.mock import patch\n"
            "from scripts.test import chunked_suite\n"
            f"sys.path.insert(0, {str(repository.recorder_directory)!r})\n"
            f"with patch.object(chunked_suite, 'REPO', {str(repository.root)!r}), "
            f"patch.object(chunked_suite, 'TESTS', {str(test_root)!r}), "
            f"patch.object(chunked_suite.subprocess, 'check_output', side_effect=lambda *args, **kwargs: {RECORDING_SCRATCH_METADATA_MARKER!r} if kwargs.get('text') else b''), "
            f"patch.object(chunked_suite, '_test_files', return_value=[{str(nested_script)!r}]), "
            "patch.object(chunked_suite, 'defined_case_reachability_failures', return_value={}), "
            "patch.object(chunked_suite, 'measure_isolated_runner_budget_scale', return_value=(None, 1)):\n"
            " assert chunked_suite.main(['--chunk', '1/1']) == 0\n"
        )
        map_path = Path(scratch) / "map.json"
        isolated_env = {RECORDING_ENV_KEY: str(map_path),
                        chunked_suite.HOST_TEST_POOL_OVERRIDE_ENV: str(Path(scratch) / "slots"),
                        chunked_suite.GATE_RUNNER_TMPDIR_BASE_ENV: gate_root}
        with (patch.dict(os.environ, recording_test_environment(isolated_env), clear=True),
              patch.dict(sys.modules, {"test_dependency_recording": repository.recorder}),
              patch.object(chunked_suite, "REPO", str(repository.root)),
              patch.object(chunked_suite, "TESTS", str(test_root)),
              patch.object(subprocess, "check_output", side_effect=lambda *args, **kwargs:
                           RECORDING_SCRATCH_METADATA_MARKER if kwargs.get("text") else b""),
              patch.object(chunked_suite, "GATE_SHORT_TMPDIR_BASE", gate_root),
              patch.object(chunked_suite, "_test_files", return_value=[str(outer_script)]),
              patch.object(chunked_suite, "defined_case_reachability_failures", return_value={}),
              patch.object(chunked_suite, "measure_isolated_runner_budget_scale", return_value=(None, 1))):
            assert chunked_suite.main(["--chunk", "1/1"]) == 0
        evidence = json.loads(map_path.read_text())
        outer_key = str(outer_script.relative_to(repository.root))
        assert str(dependency.relative_to(repository.root)) in evidence["tests"][outer_key]["paths"], evidence


def check_existing_directory_is_rejected_as_map_output():
    from unittest.mock import patch
    from scripts.test import chunked_suite

    with tempfile.TemporaryDirectory() as output, patch.dict(os.environ, recording_test_environment({RECORDING_ENV_KEY: output}), clear=True):
        wrapped = chunked_suite.chunked_dependency_recording_scope(lambda argv=None: 0)
        try:
            wrapped()
        except IsADirectoryError:
            pass
        else:
            raise AssertionError("existing directory was accepted as a map file")


def check_alternate_python_and_non_python_launches():
    # A program read from standard input is one of the launches that stay unobserved.
    with tempfile.TemporaryDirectory() as records:
        executable = shutil.which('python3')
        program = (f"import subprocess; subprocess.run([{executable!r}, '-S', '-'], stdin=subprocess.DEVNULL, check=True); "
                   f"subprocess.run([{shutil.which('true')!r}], check=True)")
        invoke_recording_probe(program, records)
        evidence = collect_recording_probe(records)
        assert not evidence['complete'] and any('Python launch' in reason for reason in evidence['reasons'])
        assert evidence['non_python_launches'] == 1


def check_failed_recorder_still_chains_customization():
    from scripts.test.test_dependency_recording import dependency_recording_environment
    with tempfile.TemporaryDirectory() as records, tempfile.TemporaryDirectory() as original:
        Path(original, 'sitecustomize.py').write_text("import os; os.environ['CHAINED_CUSTOMIZATION'] = 'yes'\n")
        env = dependency_recording_environment({**recording_test_environment(), 'PYTHONPATH': original}, records)
        shim = Path(records, 'sitecustomize.py')
        shim.write_text(shim.read_text().replace('_recorder.start_dependency_process_record(_tracer, _startup_gap)',
                                                 "(_ for _ in ()).throw(RuntimeError('forced recorder failure'))"))
        program = "import os; assert os.environ['CHAINED_CUSTOMIZATION'] == 'yes'"
        if RECORDING_INITIAL_GATE_PRELOADED:
            program += '; import spendguard; spendguard.require()'
        result = subprocess.run([sys.executable, '-c', program], env=env, text=True, capture_output=True)
        assert result.returncode == 0, result.stderr
        assert not collect_recording_probe(records)['complete']




def check_malformed_process_records_are_incomplete():
    with tempfile.TemporaryDirectory() as records:
        start = Path(records) / 'bad.start.json'
        start.write_text('{}')
        evidence = collect_recording_probe(records)
        assert not evidence['complete'] and any(start.name in reason for reason in evidence['reasons'])
    with tempfile.TemporaryDirectory() as records:
        invoke_recording_probe('pass', records)
        exit_file = next(Path(records).glob('*.exit.json'))
        record = json.loads(exit_file.read_text())
        record['paths'] = 'abc'
        exit_file.write_text(json.dumps(record))
        evidence = collect_recording_probe(records)
        assert not evidence['complete'] and any(exit_file.name in reason for reason in evidence['reasons'])


def check_directory_descriptor_open_evidence():
    with RecordingContractScratchRepository() as repository, tempfile.TemporaryDirectory(dir=repository.root) as fixture, tempfile.TemporaryDirectory() as records, tempfile.TemporaryDirectory() as outside:
        data = Path(fixture) / 'descriptor_data.json'
        data.write_text('{}')
        external = Path(outside) / 'external_data.json'
        external.write_text('{}')
        program = (f"import os; d = os.open({fixture!r}, os.O_RDONLY); "
                   f"f = os.open({data.name!r}, os.O_RDONLY, dir_fd=d); os.close(f); os.close(d); "
                   f"d = os.open({outside!r}, os.O_RDONLY); "
                   f"f = os.open({external.name!r}, os.O_RDONLY, dir_fd=d); os.close(f); os.close(d)")
        invoke_recording_probe(program, records, repository=repository)
        evidence = collect_recording_probe(records, repository=repository)
        assert str(data.relative_to(repository.root)) in evidence['opened_paths'], evidence
        assert_recording_probe_has_no_unexpected_gaps(evidence)


def check_directory_descriptor_resolution_failure_is_incomplete():
    with tempfile.TemporaryDirectory() as fixture, tempfile.TemporaryDirectory() as records:
        data = Path(fixture) / 'descriptor_failure.json'
        data.write_text('{}')
        program = ("import os, sys; "
                   "recorder = sys.modules['spendguard_test_dependency_startup']; "
                   "recorder.dependency_descriptor_path = lambda fd: None; "
                   f"d = os.open({fixture!r}, os.O_RDONLY); "
                   f"f = os.open({data.name!r}, os.O_RDONLY, dir_fd=d); os.close(f); os.close(d)")
        invoke_recording_probe(program, records)
        evidence = collect_recording_probe(records)
        assert any('relative open not resolvable' in reason for reason in evidence['reasons']), evidence


def check_absolute_directory_listing_works_without_getcwd():
    with RecordingContractScratchRepository() as repository, tempfile.TemporaryDirectory(dir=repository.root) as fixture, tempfile.TemporaryDirectory() as records:
        directory = Path(fixture)
        program = ("import os; "
                   "os.getcwd = lambda: (_ for _ in ()).throw(OSError('cwd unavailable')); "
                   f"assert os.listdir({str(directory)!r}) == []")
        invoke_recording_probe(program, records, repository=repository)
        evidence = collect_recording_probe(records, repository=repository)
        assert str(directory.relative_to(repository.root)) in evidence['listed_directories'], evidence['reasons']
        assert evidence['complete'], evidence['reasons']


def check_relative_open_uses_known_call_time_directory():
    with RecordingContractScratchRepository() as repository, tempfile.TemporaryDirectory(dir=repository.root) as fixture, tempfile.TemporaryDirectory() as records:
        with tempfile.NamedTemporaryFile(dir=fixture) as data_file:
            data_file.write(b'{}')
            data_file.flush()
            relative = Path(data_file.name).relative_to(repository.root)
            program = ("import os; "
                       "os.getcwd = lambda: (_ for _ in ()).throw(OSError('cwd unavailable')); "
                       f"d = os.open({str(relative)!r}, os.O_RDONLY); os.close(d)")
            invoke_recording_probe(program, records, repository=repository)
            evidence = collect_recording_probe(records, repository=repository)
            assert relative.as_posix() in evidence['opened_paths'], evidence['reasons']
            assert evidence['complete'], evidence['reasons']


def check_relative_open_after_unverified_directory_change_stays_incomplete():
    with RecordingContractScratchRepository() as repository, tempfile.TemporaryDirectory(dir=repository.root) as fixture, tempfile.TemporaryDirectory() as records:
        with tempfile.NamedTemporaryFile(dir=fixture) as data_file:
            program = ("import os; "
                       f"os.chdir({fixture!r}); "
                       "os.getcwd = lambda: (_ for _ in ()).throw(OSError('cwd unavailable')); "
                       f"d = os.open({Path(data_file.name).name!r}, os.O_RDONLY); os.close(d)")
            invoke_recording_probe(program, records, repository=repository)
            evidence = collect_recording_probe(records, repository=repository)
            assert not evidence['complete']
            assert any('relative open not resolvable' in reason for reason in evidence['reasons']), evidence['reasons']


def check_recording_has_no_import_shadow_modules():
    import importlib.metadata
    names = set(sys.stdlib_module_names) | set(importlib.metadata.packages_distributions())
    collisions = [str(path) for path in (RECORDING_REPO_ROOT / 'scripts' / 'test').rglob('*.py')
                  if path.stem in names and path.name != 'sitecustomize.py']
    assert not collisions, collisions


def check_recording_uses_static_coverage_startup():
    from scripts.test.test_dependency_recording import dependency_recording_environment
    with tempfile.TemporaryDirectory() as records:
        env = dependency_recording_environment({**recording_test_environment(), 'COVERAGE_PROCESS_START': 'inherited',
                                                RECORDING_ENV_KEY: 'map-instruction'}, records)
        assert RECORDING_ENV_KEY not in env
        config = Path(env['COVERAGE_PROCESS_START'])
        assert config.is_file()
        import configparser
        parsed = configparser.ConfigParser(interpolation=None)
        parsed.read(config)
        assert all(not Path(value).is_absolute() for value in parsed['run'].values())
        assert 'COVERAGE_PROCESS_CONFIG' not in env
        modules = list(Path(records).glob('*.py'))
        assert [path.name for path in modules] == ['sitecustomize.py'], modules


def check_missing_coverage_recorder_is_incomplete():
    from scripts.test.test_dependency_recording import dependency_recording_environment
    with tempfile.TemporaryDirectory() as records:
        env = dependency_recording_environment(recording_test_environment(), records)
        program = ("import runpy; "
                   f"runpy.run_path({str(Path(records) / 'sitecustomize.py')!r}); print('child ran')")
        result = subprocess.run([sys.executable, '-S', '-c', program], env=env, capture_output=True, text=True)
        assert result.returncode == 0 and result.stdout.strip() == 'child ran' and not result.stderr, result
        evidence = collect_recording_probe(records)
        assert not evidence['complete'] and any('startup' in reason for reason in evidence['reasons']), evidence


def check_recording_and_coverage_are_refused_before_tests():
    from unittest.mock import patch
    from scripts.test import chunked_suite
    with tempfile.TemporaryDirectory() as scratch:
        env = {RECORDING_ENV_KEY: str(Path(scratch) / 'map.json'), 'SPENDGUARD_COVERAGE': '1'}
        with patch.dict(os.environ, env), patch.object(chunked_suite, '_test_files') as files:
            try:
                chunked_suite.main([])
            except ValueError as error:
                assert 'SPENDGUARD_COVERAGE' in str(error)
            else:
                raise AssertionError('recording and coverage were accepted together')
            files.assert_not_called()


def check_recording_scope_retains_surviving_process():
    from contextlib import redirect_stdout
    from io import StringIO
    from unittest.mock import patch
    from scripts.test import chunked_suite
    from scripts.test.test_dependency_recording import dependency_recording_environment

    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        release = root / 'release'
        stderr_path = root / 'child.stderr'
        captured = StringIO()
        child = None
        directories = []
        test_name = 'surviving-test'

        def run_with_survivor(argv):
            nonlocal child
            record_dir = Path(chunked_suite.DEPENDENCY_RUN_STATE['directory']) / test_name
            chunked_suite.DEPENDENCY_RUN_STATE['tests'][test_name] = str(record_dir)
            env = dependency_recording_environment(recording_test_environment(), str(record_dir))
            program = ("import pathlib, subprocess, sys, time; "
                       f"p = pathlib.Path({str(release)!r}); print('ready', flush=True); "
                       f"exec('while not p.exists():\\n time.sleep({RECORDING_SURVIVOR_POLL_SECONDS})'); "
                       "subprocess.run([sys.executable, '-c', 'pass'], check=True)")
            with stderr_path.open('w') as stderr:
                child = subprocess.Popen([sys.executable, '-c', program], env=env,
                                         stdout=subprocess.PIPE, stderr=stderr, text=True)
            assert child.stdout.readline().strip() == 'ready'
            directories.append(record_dir.parent)
            return 0

        try:
            with (patch.dict(os.environ, recording_test_environment({RECORDING_ENV_KEY: str(root / 'map.json')}), clear=True),
                  patch.object(chunked_suite, 'dependency_dynamic_code_scope', return_value=(0, [])),
                  redirect_stdout(captured)):
                assert chunked_suite.chunked_dependency_recording_scope(run_with_survivor)() == 0
            assert directories[0].is_dir(), captured.getvalue()
            message = captured.getvalue().splitlines()
            assert len(message) == 1, message
            assert str(directories[0]) in message[0] and test_name in message[0]
            assert '1 live or unknown process(es)' in message[0]
            release.touch()
            assert child.wait(timeout=RECORDING_SURVIVOR_WAIT_SECONDS) == 0
            assert not stderr_path.read_text(), stderr_path.read_text()
        finally:
            release.touch()
            if child is not None:
                child.wait(timeout=RECORDING_SURVIVOR_WAIT_SECONDS)
                child.stdout.close()
            for directory in directories:
                shutil.rmtree(directory, ignore_errors=True)


def check_recording_scope_removes_finished_processes():
    from unittest.mock import patch
    from scripts.test import chunked_suite
    directories = []
    with tempfile.TemporaryDirectory() as scratch:
        def run_without_survivor(argv):
            directories.append(Path(chunked_suite.DEPENDENCY_RUN_STATE['directory']))
            return 0
        with (patch.dict(os.environ, recording_test_environment({RECORDING_ENV_KEY: str(Path(scratch) / 'map.json')}), clear=True),
              patch.object(chunked_suite, 'dependency_dynamic_code_scope', return_value=(0, []))):
            assert chunked_suite.chunked_dependency_recording_scope(run_without_survivor)() == 0
        assert not directories[0].exists()


def snapshot_recording_interpreter_installation():
    import site
    import sysconfig
    roots = {Path(path) for path in (*site.getsitepackages(), sysconfig.get_path('scripts')) if path}
    snapshots = {}
    for root in roots:
        if not root.is_dir():
            continue
        entries = {}
        for directory, directories, files in os.walk(root):
            directories[:] = [name for name in directories if name != '__pycache__']
            for name in (*directories, *files):
                path = Path(directory) / name
                if name in files and path.suffix == '.pyc':
                    continue
                stat = path.lstat()
                # Child cache creation changes directory timestamps, not installation state.
                entries[str(path.relative_to(root))] = ((stat.st_mode,) if path.is_dir() and not path.is_symlink()
                                                       else (stat.st_mode, stat.st_size, stat.st_mtime_ns))
        snapshots[str(root)] = entries
    return snapshots


def assert_recording_installation_unchanged(before):
    after = snapshot_recording_interpreter_installation()
    differences = [str(Path(root) / name) for root in before.keys() | after.keys()
                   for name in before.get(root, {}).keys() | after.get(root, {}).keys()
                   if before.get(root, {}).get(name) != after.get(root, {}).get(name)]
    if differences:
        print("interpreter installation changed:", flush=True)
        for path in sorted(differences):
            print(path, flush=True)
    assert not differences, f"interpreter installation changed: {sorted(differences)}"


def check_installation_snapshot_excludes_bytecode_only():
    import site
    import sysconfig
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        package = root / 'package'
        package.mkdir()
        with (patch.object(site, 'getsitepackages', return_value=[str(root)]),
              patch.object(sysconfig, 'get_path', return_value=str(root))):
            before = snapshot_recording_interpreter_installation()
            cache = package / '__pycache__'
            cache.mkdir()
            (cache / 'x.pyc').write_bytes(b'cache')
            (root / 'standalone.pyc').write_bytes(b'cache')
            assert_recording_installation_unchanged(before)
            source = package / 'new.py'
            metadata = root / 'new.dist-info'
            source.write_text('VALUE = 1\n')
            metadata.write_text('metadata')
            try:
                assert_recording_installation_unchanged(before)
            except AssertionError as error:
                assert str(source) in str(error) and str(metadata) in str(error), error
            else:
                raise AssertionError('installation files were not detected')


def check_recorded_runner_preserves_interpreter_installation():
    before = snapshot_recording_interpreter_installation()
    check_chunked_runner_merges_dependency_map()
    assert_recording_installation_unchanged(before)


def check_deploy_mock_does_not_launch_host_installer():
    program = (
        "import pathlib, runpy, sys; "
        "from unittest.mock import patch; "
        "from spendguard.platform import offline_python_build; "
        "sys.path.insert(0, str(pathlib.Path(sys.argv[1]).parent)); "
        "guard = patch.object(offline_python_build, 'ensure_python_build_pip', "
        "side_effect=AssertionError('unexpected host pip bootstrap')); "
        "guard.start(); runpy.run_path(sys.argv[1], run_name='__main__')"
    )
    result = subprocess.run([sys.executable, '-c', program, str(RECORDING_TEST_ROOT / 'test_deploy_bulletproof.py')],
                            env=recording_test_environment(), text=True, capture_output=True)
    assert result.returncode == 0, result.stdout + result.stderr


def check_installation_differences_printed_before_assertion():
    from contextlib import redirect_stdout
    from io import StringIO
    from unittest.mock import patch

    root = str(RECORDING_TEST_ROOT)
    before = {root: {'z': (1,), 'a': (1,)}}
    output = StringIO()
    with (patch.dict(globals(), {'snapshot_recording_interpreter_installation': lambda: {root: {}}}),
          redirect_stdout(output)):
        try:
            assert_recording_installation_unchanged(before)
        except AssertionError:
            pass
        else:
            raise AssertionError('installation changes were accepted')
    assert output.getvalue().splitlines() == [
        'interpreter installation changed:', *(str(Path(root) / name) for name in ('a', 'z')),
    ]


def check_missing_or_broken_coverage_hook_refused():
    import importlib.metadata
    import sysconfig
    import venv
    distribution = importlib.metadata.distribution('coverage')
    metadata = Path(distribution._path)
    hooks = [Path(distribution.locate_file(entry)) for entry in distribution.files or ()
             if entry.suffix == '.pth' and Path(distribution.locate_file(entry)).is_file()]
    assert hooks, 'coverage distribution has no installed hook to exercise'
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        environment = root / 'venv'
        venv.EnvBuilder(system_site_packages=True, with_pip=False).create(environment)
        interpreter = environment / Path(sys.executable).relative_to(sys.prefix)
        purelib = environment / Path(sysconfig.get_path('purelib')).relative_to(sys.prefix)
        shutil.copytree(metadata, purelib / metadata.name)
        marker = root / 'test-started'
        probe = ("import json, sys; sys.path.extend(json.loads(sys.argv[3])); sys.path.insert(0, sys.argv[1]); "
                 "from scripts.test.chunked_suite import chunked_dependency_recording_scope; "
                 "from pathlib import Path; "
                 "chunked_dependency_recording_scope(lambda argv: Path(sys.argv[2]).touch())()")
        env = recording_test_environment({RECORDING_ENV_KEY: str(root / 'map.json')})
        for broken in (False, True):
            if broken:
                (purelib / hooks[0].name).write_text('import coverage; raise RuntimeError("broken hook")\n')
            result = subprocess.run([str(interpreter), '-c', probe, str(RECORDING_REPO_ROOT), str(marker), json.dumps(sys.path)],
                                    env=env, capture_output=True, text=True)
            assert result.returncode != 0 and str(interpreter) in result.stderr, result
            assert 'coverage' in result.stderr and 'hook' in result.stderr, result.stderr
            assert not marker.exists(), 'test started despite missing or broken coverage hook'


RECORDING_CONTRACT_CHECKS = (
    check_recording_aggregation_reuses_source_scopes,
    check_recording_aggregation_full_suite_scale,
    check_installation_snapshot_excludes_bytecode_only,
    check_installation_differences_printed_before_assertion,
    check_deploy_mock_does_not_launch_host_installer,
    check_recorded_runner_preserves_interpreter_installation,
    check_missing_or_broken_coverage_hook_refused,
    check_recording_scope_retains_surviving_process,
    check_recording_scope_removes_finished_processes,
    check_recording_has_no_import_shadow_modules,
    check_recording_uses_static_coverage_startup,
    check_failed_recorder_still_chains_customization,
    check_missing_coverage_recorder_is_incomplete,
    check_recording_and_coverage_are_refused_before_tests,
    check_alternate_python_and_non_python_launches,
    check_malformed_process_records_are_incomplete,
    check_directory_descriptor_open_evidence,
    check_directory_descriptor_resolution_failure_is_incomplete,
    check_absolute_directory_listing_works_without_getcwd,
    check_relative_open_uses_known_call_time_directory,
    check_relative_open_after_unverified_directory_change_stays_incomplete,
    check_recorded_lazy_and_data_dependencies,
    check_recorded_python_descendant_dependencies,
    check_recorded_child_function_execution,
    check_recorded_gate_startup_execution,
    check_reinvoked_recording_shim_is_incomplete,
    check_untracked_prestartup_execution_is_incomplete,
    check_recording_keeps_default_coverage_sqlite_exemption,
    check_recording_overrides_inherited_coverage_config,
    check_dependency_paths_reuse_interpreter_roots,
    check_missing_execution_record_is_incomplete,
    check_recorded_abrupt_exit_needs_its_journal,
    check_killed_python_child_needs_its_journal,
    check_recorded_uninstrumented_python_is_incomplete,
    check_isolated_launch_reason_identifies_invocation,
    check_recorded_interpreter_option_grammar,
    check_recorded_launch_diagnostics_do_not_change_failures,
    check_unreadable_identity_does_not_prevent_start,
    check_recorded_identity_matches_child_observations,
    check_legacy_written_map_preserves_selection,
    check_indistinguishable_launches_remain_unattributed,
    check_killed_start_reason_identifies_interpreter,
    check_launch_environment_presence_is_reported_without_values,
    check_exec_start_reason_identifies_replaced_image,
    check_recorded_pid_start_count_states_observation,
    check_recorded_reason_detail_json_round_trip,
    check_startup_failure_reason_identifies_interpreter,
    check_python_named_noninterpreter_is_not_a_descendant_gap,
    check_path_resolved_interpreter_is_accounted,
    check_missing_process_record_is_incomplete,
    check_recorded_fork_descendant_dependencies,
    check_parent_launch_entries_match_started_children,
    check_multiprocessing_child_without_recorder_environment_is_recorded,
    check_recorded_multiprocessing_spawn_descendant_dependencies,
    check_recorded_abrupt_fork_needs_its_journal,
    check_uninstrumented_posix_spawn_is_incomplete,
    check_exec_without_exit_is_incomplete,
    check_recording_preserves_interpreter_mode,
    check_recording_disabled_has_no_startup_change,
    check_chunked_runner_merges_dependency_map,
    check_nested_runner_retains_outer_dependency_records,
    check_existing_directory_is_rejected_as_map_output,
)

if __name__ == "__main__":
    installation_before = snapshot_recording_interpreter_installation()
    selected = set(sys.argv[1:])
    for check in RECORDING_CONTRACT_CHECKS:
        if not selected or check.__name__ in selected:
            check()
            print(f"{check.__name__}: PASS")
    assert_recording_installation_unchanged(installation_before)
