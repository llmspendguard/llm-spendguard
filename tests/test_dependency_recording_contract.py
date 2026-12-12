"""Pins for per-process dependency recording and descendant completeness."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

RECORDING_INITIAL_GATE_PRELOADED = "spendguard" in sys.modules
RECORDING_REPO_ROOT = Path(__file__).resolve().parent.parent
RECORDING_TEST_ROOT = RECORDING_REPO_ROOT / "tests"
RECORDING_ENV_KEY = "SPENDGUARD_TEST_DEPENDENCY_MAP"
sys.path.insert(0, str(RECORDING_REPO_ROOT))


def invoke_recording_probe(program, record_dir, enabled=True):
    env = dict(os.environ)
    env.pop(RECORDING_ENV_KEY, None)
    if enabled:
        from scripts.test.test_dependency_recording import dependency_recording_environment
        env = dependency_recording_environment(env, str(record_dir))
    result = subprocess.run([sys.executable, "-c", program], cwd=RECORDING_REPO_ROOT,
                            env=env, text=True, capture_output=True, check=True)
    return result.stdout.strip()


def collect_recording_probe(record_dir):
    from scripts.test.test_dependency_recording import merge_dependency_process_records
    return merge_dependency_process_records(str(record_dir))


def assert_recording_probe_has_no_unexpected_gaps(evidence):
    if RECORDING_INITIAL_GATE_PRELOADED:
        assert evidence["complete"], evidence
    else:
        assert evidence["complete"] or all("startup" in reason for reason in evidence["reasons"]), evidence


def check_recorded_lazy_and_data_dependencies():
    with tempfile.TemporaryDirectory(dir=RECORDING_TEST_ROOT) as fixture, tempfile.TemporaryDirectory() as records:
        root = Path(fixture)
        module = root / "lazy_recording_fixture.py"
        data = root / "recording_fixture.json"
        module.write_text("VALUE = 1\n")
        data.write_text("{}\n")
        program = (f"import sys; sys.path.insert(0, {str(root)!r}); "
                   f"import lazy_recording_fixture; open({str(data)!r}).read(); "
                   f"open({str(Path(records) / 'outside.json')!r}, 'w').write('{{}}')")
        invoke_recording_probe(program, records)
        evidence = collect_recording_probe(records)
        expected = {str(module.relative_to(RECORDING_REPO_ROOT)), str(data.relative_to(RECORDING_REPO_ROOT))}
        assert expected <= set(evidence["paths"]), evidence
        assert str(data.relative_to(RECORDING_REPO_ROOT)) in evidence["opened_paths"]
        assert all(not Path(path).is_absolute() and not path.startswith("../") for path in evidence["paths"])
        assert_recording_probe_has_no_unexpected_gaps(evidence)


def check_recorded_python_descendant_dependencies():
    with tempfile.TemporaryDirectory(dir=RECORDING_TEST_ROOT) as fixture, tempfile.TemporaryDirectory() as records:
        module = Path(fixture) / "child_recording_fixture.py"
        module.write_text("VALUE = 1\n")
        child = f"import sys; sys.path.insert(0, {fixture!r}); import child_recording_fixture"
        program = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}], check=True)"
        invoke_recording_probe(program, records)
        evidence = collect_recording_probe(records)
        assert str(module.relative_to(RECORDING_REPO_ROOT)) in evidence["paths"], evidence
        assert_recording_probe_has_no_unexpected_gaps(evidence)


def check_recorded_child_function_execution():
    with tempfile.TemporaryDirectory(dir=RECORDING_TEST_ROOT) as fixture, tempfile.TemporaryDirectory() as records:
        module = Path(fixture) / "child_function_recording_fixture.py"
        module.write_text("def called():\n    return 1\n\ndef sibling():\n    return 2\n")
        child = f"import sys; sys.path.insert(0, {fixture!r}); import child_function_recording_fixture as m; m.called()"
        program = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}], check=True)"
        invoke_recording_probe(program, records)
        evidence = collect_recording_probe(records)
        units = evidence["units"][str(module.relative_to(RECORDING_REPO_ROOT))]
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
        assert "<module>" in evidence["units"][path], evidence


def check_gate_preloaded_without_coverage_is_incomplete():
    if not RECORDING_INITIAL_GATE_PRELOADED:
        return
    from scripts.test.test_dependency_recording import dependency_recording_environment
    with tempfile.TemporaryDirectory() as records:
        env = dependency_recording_environment(os.environ, records)
        env.pop("COVERAGE_PROCESS_START", None)
        env.pop("COVERAGE_PROCESS_CONFIG", None)
        subprocess.run([sys.executable, "-c", "pass"], env=env, check=True)
        evidence = collect_recording_probe(records)
        assert not evidence["complete"] and any("startup" in reason for reason in evidence["reasons"]), evidence


def check_untracked_prestartup_execution_is_incomplete():
    from scripts.test.test_dependency_recording import dependency_recording_environment
    import sysconfig
    with tempfile.TemporaryDirectory(dir=RECORDING_TEST_ROOT) as fixture, tempfile.TemporaryDirectory() as records:
        module = Path(fixture) / "prestartup_execution_fixture.py"
        module.write_text("VALUE = 1\n")
        env = dependency_recording_environment(os.environ, records)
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
        env = dependency_recording_environment({**os.environ, "COVERAGE_FILE": "other"}, records)
        assert "COVERAGE_FILE" not in env, env["COVERAGE_FILE"]


def check_recording_overrides_inherited_coverage_config():
    from scripts.test.test_dependency_recording import dependency_recording_environment
    with tempfile.TemporaryDirectory() as records:
        env = dependency_recording_environment({**os.environ, "COVERAGE_PROCESS_CONFIG": "invalid"}, records)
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


def check_recorded_abrupt_exit_is_incomplete():
    with tempfile.TemporaryDirectory() as records:
        program = "import subprocess, sys; subprocess.run([sys.executable, '-c', 'import os; os._exit(0)'], check=True)"
        invoke_recording_probe(program, records)
        evidence = collect_recording_probe(records)
        assert not evidence["complete"] and evidence["reasons"], evidence


def check_recorded_fork_descendant_dependencies():
    with tempfile.TemporaryDirectory(dir=RECORDING_TEST_ROOT) as fixture, tempfile.TemporaryDirectory() as records:
        module = Path(fixture) / "fork_recording_fixture.py"
        module.write_text("VALUE = 1\n")
        program = ("import os, sys\n"
                   "pid = os.fork()\n"
                   "if not pid:\n"
                   f" sys.path.insert(0, {fixture!r})\n"
                   " import fork_recording_fixture\n"
                   " sys.exit(0)\n"
                   "os.waitpid(pid, 0)\n")
        invoke_recording_probe(program, records)
        evidence = collect_recording_probe(records)
        assert str(module.relative_to(RECORDING_REPO_ROOT)) in evidence["paths"], evidence
        assert_recording_probe_has_no_unexpected_gaps(evidence)


def check_recorded_abrupt_fork_is_incomplete():
    with tempfile.TemporaryDirectory() as records:
        program = "import os\npid = os.fork()\nif not pid: os._exit(0)\nos.waitpid(pid, 0)\n"
        invoke_recording_probe(program, records)
        evidence = collect_recording_probe(records)
        assert not evidence["complete"] and evidence["reasons"], evidence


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


def check_killed_python_child_is_incomplete():
    with tempfile.TemporaryDirectory() as records:
        child = "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"
        program = ("import signal, subprocess, sys\n"
                   f"child = subprocess.run([sys.executable, '-c', {child!r}])\n"
                   "assert child.returncode == -signal.SIGKILL\n")
        invoke_recording_probe(program, records)
        evidence = collect_recording_probe(records)
        assert not evidence["complete"] and evidence["reasons"], evidence


def check_recorded_uninstrumented_python_is_incomplete():
    with tempfile.TemporaryDirectory() as records:
        program = "import subprocess, sys; subprocess.run([sys.executable, '-S', '-c', 'pass'], check=True)"
        invoke_recording_probe(program, records)
        evidence = collect_recording_probe(records)
        assert not evidence["complete"] and evidence["reasons"], evidence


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
    with tempfile.TemporaryDirectory() as fixture, tempfile.TemporaryDirectory() as records:
        executable = Path(fixture) / "interpreter_alias"
        executable.symlink_to(sys.executable)
        program = ("import os, subprocess\n"
                   f"os.environ['PATH'] = {fixture!r} + os.pathsep + os.environ.get('PATH', '')\n"
                   f"subprocess.run([{executable.name!r}, '-S', '-c', 'pass'], check=True)\n")
        invoke_recording_probe(program, records)
        evidence = collect_recording_probe(records)
        assert not evidence["complete"] and evidence["reasons"], evidence


def check_recording_preserves_interpreter_mode():
    # Compare the same descendant with recording off and on in whichever mode invokes this test.
    child = ("import json, sys; loaded = 'spendguard' in sys.modules; "
             "import spendguard; "
             "exec('try:\\n spendguard.require()\\n enforcing = True\\nexcept Exception:\\n enforcing = False'); "
             "print(json.dumps([loaded, enforcing]))")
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

    with tempfile.TemporaryDirectory(dir=RECORDING_TEST_ROOT) as fixture, tempfile.TemporaryDirectory() as scratch:
        script = Path(fixture) / "test_runner_recording_fixture.py"
        script.write_text("open(__file__).read()\n")
        map_path = Path(scratch) / "map.json"
        isolated_env = {RECORDING_ENV_KEY: str(map_path),
                        chunked_suite.HOST_TEST_POOL_OVERRIDE_ENV: str(Path(scratch) / "slots")}
        with (patch.dict(os.environ, isolated_env),
              patch.object(chunked_suite, "_test_files", return_value=[str(script)]),
              patch.object(chunked_suite, "defined_case_reachability_failures", return_value={}),
              patch.object(chunked_suite, "measure_isolated_runner_budget_scale", return_value=(None, 1))):
            assert chunked_suite.main(["--chunk", "1/1"]) == 0
        evidence = json.loads(map_path.read_text())
        relative = str(script.relative_to(RECORDING_REPO_ROOT))
        assert relative in evidence["tests"], evidence
        assert relative in evidence["tests"][relative]["paths"], evidence
        assert_recording_probe_has_no_unexpected_gaps(evidence["tests"][relative])
        assert evidence["commit"] and isinstance(evidence["dirty"], bool), evidence


def check_nested_runner_retains_outer_dependency_records():
    from unittest.mock import patch
    from scripts.test import chunked_suite

    with tempfile.TemporaryDirectory(dir=RECORDING_TEST_ROOT) as fixture, tempfile.TemporaryDirectory() as scratch:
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
            f"with patch.object(chunked_suite, '_test_files', return_value=[{str(nested_script)!r}]), "
            "patch.object(chunked_suite, 'defined_case_reachability_failures', return_value={}), "
            "patch.object(chunked_suite, 'measure_isolated_runner_budget_scale', return_value=(None, 1)):\n"
            " assert chunked_suite.main(['--chunk', '1/1']) == 0\n"
        )
        map_path = Path(scratch) / "map.json"
        isolated_env = {RECORDING_ENV_KEY: str(map_path),
                        chunked_suite.HOST_TEST_POOL_OVERRIDE_ENV: str(Path(scratch) / "slots")}
        with (patch.dict(os.environ, isolated_env),
              patch.object(chunked_suite, "_test_files", return_value=[str(outer_script)]),
              patch.object(chunked_suite, "defined_case_reachability_failures", return_value={}),
              patch.object(chunked_suite, "measure_isolated_runner_budget_scale", return_value=(None, 1))):
            assert chunked_suite.main(["--chunk", "1/1"]) == 0
        evidence = json.loads(map_path.read_text())
        outer_key = str(outer_script.relative_to(RECORDING_REPO_ROOT))
        assert str(dependency.relative_to(RECORDING_REPO_ROOT)) in evidence["tests"][outer_key]["paths"], evidence


def check_existing_directory_is_rejected_as_map_output():
    from unittest.mock import patch
    from scripts.test import chunked_suite

    with tempfile.TemporaryDirectory() as output, patch.dict(os.environ, {RECORDING_ENV_KEY: output}):
        wrapped = chunked_suite.chunked_dependency_recording_scope(lambda argv=None: 0)
        try:
            wrapped()
        except IsADirectoryError:
            pass
        else:
            raise AssertionError("existing directory was accepted as a map file")


RECORDING_CONTRACT_CHECKS = (
    check_recorded_lazy_and_data_dependencies,
    check_recorded_python_descendant_dependencies,
    check_recorded_child_function_execution,
    check_recorded_gate_startup_execution,
    check_gate_preloaded_without_coverage_is_incomplete,
    check_untracked_prestartup_execution_is_incomplete,
    check_recording_keeps_default_coverage_sqlite_exemption,
    check_recording_overrides_inherited_coverage_config,
    check_dependency_paths_reuse_interpreter_roots,
    check_missing_execution_record_is_incomplete,
    check_recorded_abrupt_exit_is_incomplete,
    check_killed_python_child_is_incomplete,
    check_recorded_uninstrumented_python_is_incomplete,
    check_python_named_noninterpreter_is_not_a_descendant_gap,
    check_path_resolved_interpreter_is_accounted,
    check_missing_process_record_is_incomplete,
    check_recorded_fork_descendant_dependencies,
    check_recorded_abrupt_fork_is_incomplete,
    check_uninstrumented_posix_spawn_is_incomplete,
    check_exec_without_exit_is_incomplete,
    check_recording_preserves_interpreter_mode,
    check_recording_disabled_has_no_startup_change,
    check_chunked_runner_merges_dependency_map,
    check_nested_runner_retains_outer_dependency_records,
    check_existing_directory_is_rejected_as_map_output,
)

if __name__ == "__main__":
    selected = set(sys.argv[1:])
    for check in RECORDING_CONTRACT_CHECKS:
        if not selected or check.__name__ in selected:
            check()
            print(f"{check.__name__}: PASS")
