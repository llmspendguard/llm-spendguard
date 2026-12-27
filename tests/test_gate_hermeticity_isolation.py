"""Offline regression proof for the shared gate child environment and CLI barrier."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-gate-hermeticity-isolation-")
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

if __name__ == "__main__" and os.environ.get("SPENDGUARD_TEST_ISOLATED") != "1":
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.execv(sys.executable, [sys.executable, *sys.argv])

import spendguard

spendguard.require()

HERMETICITY_REPO_ROOT = Path(__file__).resolve().parents[1]
HERMETICITY_CLOCK_ORIGIN = 0
HERMETICITY_SUCCESS_RETURN_CODE = 0
HERMETICITY_SQLITE_FILENAME = "hermeticity.sqlite3"
HERMETICITY_FROZEN_HOME_SQLITE_FILENAME = "frozen-home-hermeticity.sqlite3"
HERMETICITY_SQLITE_READ_ONLY_URI_QUERY = "mode=ro"
HERMETICITY_SQLITE_PROOF_DDL = "CREATE TABLE isolation_proof (proof_value INTEGER)"
HERMETICITY_COVERAGE_PARALLEL_SUFFIX = "host.pid.random"
HERMETICITY_GATE_DISABLE_ENV_NAME = "GATE_DISABLE"
HERMETICITY_GATE_DISABLE_VALUE = "1"
HERMETICITY_UNDECLARED_CREDENTIAL_NAMES = (
    "ZAI_CODING_API_KEY", "OPENAI_ADMIN_KEY", "ANTHROPIC_ADMIN_KEY", "ANTHROPIC_AUTH_TOKEN", "HF_TOKEN", "MODAL_TOKEN_ID",
    "MODAL_TOKEN_SECRET", "VAST_API_KEY", "RUNPOD_API_KEY", "LAMBDA_API_KEY", "A_VENDOR_ADDED_LATER_API_KEY")
sys.path.insert(0, str(HERMETICITY_REPO_ROOT))
from scripts.test import chunked_suite  # noqa: E402
from scripts.test import test_dependency_recording as hermeticity_dependency_recording  # noqa: E402
from spendguard import config, conv  # noqa: E402
from spendguard.generate.execution.execution_accessors import PROVIDERS  # noqa: E402
from spendguard.store.configuration import isolated_sqlite_audit, ledger_connection  # noqa: E402
from spendguard.platform.host_scheduler_boundary import HOST_SCHEDULER_REDIRECT_ENV  # noqa: E402
import test_runner as hermeticity_pytest_runner  # noqa: E402


def verify_runner_child_drops_inherited_gate_disable():
    with tempfile.TemporaryDirectory(dir=chunked_suite.GATE_SHORT_TMPDIR_BASE) as root, patch.dict(
            os.environ, {HERMETICITY_GATE_DISABLE_ENV_NAME: HERMETICITY_GATE_DISABLE_VALUE}):
        environment = chunked_suite._child_env(root, root, hermeticity_pytest_runner.MIN_RUNNER_SCALE)
        child_program = (
            "import os, subprocess, sys; "
            "key, value = sys.argv[1:]; "
            "assert key not in os.environ; "
            "os.environ[key] = value; "
            "subprocess.run([sys.executable, '-c', "
            "'import os,sys; assert os.environ[sys.argv[1]] == sys.argv[2]', key, value], check=True)"
        )
        chunked_suite.subprocess.run(
            [sys.executable, "-c", child_program, HERMETICITY_GATE_DISABLE_ENV_NAME,
             HERMETICITY_GATE_DISABLE_VALUE], env=environment, check=True,
        )


def verify_child_never_receives_a_vendor_credential():
    """A host that has vendor keys loaded gives tests the same environment as CI, which has none."""
    declared = {spec["key_env"] for spec in PROVIDERS.values() if spec.get("key_env")}
    names = declared | set(HERMETICITY_UNDECLARED_CREDENTIAL_NAMES)
    with tempfile.TemporaryDirectory(dir=chunked_suite.GATE_SHORT_TMPDIR_BASE) as root, patch.dict(
            os.environ, {name: "made-up-value" for name in names}):
        environment = chunked_suite._child_env(root, root, hermeticity_pytest_runner.MIN_RUNNER_SCALE)
    assert declared and not names & set(environment), sorted(names & set(environment))
    assert environment["PATH"] == os.environ["PATH"]


def verify_chunked_child_home_and_scheduler_roots():
    """The child cannot inherit the operator's home or scheduler destination."""
    with tempfile.TemporaryDirectory(dir=chunked_suite.GATE_SHORT_TMPDIR_BASE) as root:
        child_root = Path(root).resolve()
        scratch_home = child_root / "home"
        scratch_tmpdir = child_root / "tmp"
        scratch_home.mkdir()
        scratch_tmpdir.mkdir()
        environment = chunked_suite._child_env(
            str(scratch_home), str(scratch_tmpdir), hermeticity_pytest_runner.MIN_RUNNER_SCALE
        )
        for key in ("HOME", "SPENDGUARD_HOME", HOST_SCHEDULER_REDIRECT_ENV):
            assert Path(environment[key]).resolve().is_relative_to(child_root), key
        assert Path(environment["HOME"]).resolve() == scratch_home
        assert Path(environment["SPENDGUARD_HOME"]).resolve() == scratch_home / chunked_suite.GATE_STATE_HOME_DIRECTORY_NAME
        assert Path(environment["SPENDGUARD_HOME"]).is_dir()
        assert Path(environment[HOST_SCHEDULER_REDIRECT_ENV]).resolve() == scratch_tmpdir
    with patch.object(chunked_suite.subprocess, "Popen") as child_process:
        child_process.return_value.communicate.return_value = ("", "")
        child_process.return_value.returncode = HERMETICITY_SUCCESS_RETURN_CODE
        chunked_suite._run_one(__file__, hermeticity_pytest_runner.MIN_RUNNER_SCALE)
    actual_environment = child_process.call_args.kwargs["env"]
    actual_root = Path(actual_environment["HOME"]).resolve()
    for key in ("HOME", "SPENDGUARD_HOME", HOST_SCHEDULER_REDIRECT_ENV):
        assert Path(actual_environment[key]).resolve().is_relative_to(actual_root), key
    assert not actual_root.exists()


def verify_hermeticity_with_inherited_coverage_data_path():
    with tempfile.TemporaryDirectory(dir=chunked_suite.GATE_SHORT_TMPDIR_BASE) as inherited_dir:
        inherited_data = str(Path(inherited_dir) / config.COVERAGE_DEFAULT_DATA_FILE_NAME)
        with patch.dict(os.environ, {
                isolated_sqlite_audit.COVERAGE_DATA_FILE_ENVIRONMENT_KEY: inherited_data,
                hermeticity_dependency_recording.DEPENDENCY_COVERAGE_DATA_ENV: inherited_data}):
            verify_gate_hermeticity_isolation_contract()


def verify_gate_hermeticity_isolation_contract():
    with tempfile.TemporaryDirectory(dir=chunked_suite.GATE_SHORT_TMPDIR_BASE) as scratch_home, \
            tempfile.TemporaryDirectory(dir=chunked_suite.GATE_SHORT_TMPDIR_BASE) as scratch_tmpdir, \
            tempfile.TemporaryDirectory(dir=chunked_suite.GATE_SHORT_TMPDIR_BASE) as external_tool_home:
        expected_home = str(Path(scratch_home).resolve())
        expected_tmpdir = str(Path(scratch_tmpdir).resolve())
        environment = chunked_suite._child_env(
            scratch_home, scratch_tmpdir, hermeticity_pytest_runner.MIN_RUNNER_SCALE
        )
        assert hermeticity_pytest_runner._child_env is chunked_suite._child_env
        assert hermeticity_pytest_runner._child_env(
            scratch_home, scratch_tmpdir, hermeticity_pytest_runner.MIN_RUNNER_SCALE
        ) == environment
        for home_key in chunked_suite.GATE_ISOLATED_HOME_ENV_NAMES:
            assert environment[home_key] == expected_home
        assert environment[chunked_suite.GATE_ISOLATED_TMPDIR_ENV_NAME] == expected_tmpdir
        assert environment[chunked_suite.GATE_TEST_ISOLATED_ENV] == chunked_suite.GATE_TEST_ENABLED
        assert environment[config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY] == config.CLI_TEST_OFFLINE_ENABLED_VALUE
        with patch.dict(os.environ, environment):
            with sqlite3.connect(Path(scratch_home) / HERMETICITY_SQLITE_FILENAME) as isolated_connection:
                isolated_connection.execute(HERMETICITY_SQLITE_PROOF_DDL)
            alias_root = Path(external_tool_home) / "home-alias"
            alias_root.symlink_to(scratch_home, target_is_directory=True)
            escape_link = Path(scratch_home) / "outside-alias"
            escape_link.symlink_to(external_tool_home, target_is_directory=True)
            with patch.object(isolated_sqlite_audit, "ISOLATED_SQLITE_IMPORT_HOME_ROOT", alias_root), patch.dict(
                    os.environ, {key: external_tool_home for key in config.ISOLATED_SQLITE_ROOT_ENVIRONMENT_KEYS}):
                ledger_connection.validate_isolated_sqlite_open_path(Path(scratch_home) / HERMETICITY_SQLITE_FILENAME)
            try:
                ledger_connection.validate_isolated_sqlite_open_path(escape_link / HERMETICITY_SQLITE_FILENAME)
            except config.IsolatedSQLitePathError:
                print("[OK] SQLite symlink escape refused")
            else:
                raise AssertionError("SQLite symlink escape accepted")
            with tempfile.TemporaryDirectory() as redirected_home, patch.dict(
                    os.environ, {
                        config.LEDGER_HOME_EXPANSION_ENVIRONMENT_KEY: redirected_home,
                        config.LEDGER_HOME_ENVIRONMENT_KEY: redirected_home,
                    }):
                os.environ.pop(chunked_suite.GATE_ISOLATED_TMPDIR_ENV_NAME, None)
                frozen_home_database = config.HOME / HERMETICITY_FROZEN_HOME_SQLITE_FILENAME
                with sqlite3.connect(frozen_home_database) as frozen_home_connection:
                    frozen_home_connection.execute(HERMETICITY_SQLITE_PROOF_DDL)
                frozen_home_database.unlink()
            outside_uri = (
                f"{config.SQLITE_FILE_URI_SCHEME}:{Path(__file__).resolve()}?"
                f"{HERMETICITY_SQLITE_READ_ONLY_URI_QUERY}"
            )
            try:
                sqlite3.connect(outside_uri, uri=True)
            except config.IsolatedSQLitePathError as guard_error:
                print(f"[OK] SQLite confinement guard fired: {guard_error}")
            else:
                raise AssertionError("isolated SQLite connection escaped scratch roots")
            coverage_data_path = Path(external_tool_home) / (
                f"{config.COVERAGE_DEFAULT_DATA_FILE_NAME}.{HERMETICITY_COVERAGE_PARALLEL_SUFFIX}"
            )
            with patch.dict(os.environ, {isolated_sqlite_audit.COVERAGE_DATA_FILE_ENVIRONMENT_KEY:
                                         str(Path(external_tool_home) / config.COVERAGE_DEFAULT_DATA_FILE_NAME)}):
                with sqlite3.connect(coverage_data_path) as coverage_connection:
                    coverage_connection.execute(HERMETICITY_SQLITE_PROOF_DDL)
            assert coverage_data_path.is_file()
        environment["COVERAGE_PROCESS_START"] = hermeticity_pytest_runner.RCFILE
        with patch.dict(os.environ, {"COVERAGE_PROCESS_START": environment["COVERAGE_PROCESS_START"]}), \
                patch.object(hermeticity_pytest_runner, "COVERAGE", True), \
                patch.object(hermeticity_pytest_runner.tempfile, "mkdtemp",
                          side_effect=[scratch_home, scratch_tmpdir]), \
                patch.object(hermeticity_pytest_runner, "time", private_module_time(
                        hermeticity_pytest_runner, monotonic=Mock(return_value=HERMETICITY_CLOCK_ORIGIN))), \
                patch.object(hermeticity_pytest_runner, "run_runner_subprocess", return_value=(SimpleNamespace(
                    returncode=HERMETICITY_SUCCESS_RETURN_CODE, stdout="", stderr=""), os.getpid())) as runner_child:
            hermeticity_pytest_runner.test_script(__file__, hermeticity_pytest_runner.MIN_RUNNER_SCALE)
        # The coverage shim prepends a scratch directory; preserve every other
        # expected entry and the complete original Python path.
        # The pytest runner intentionally replaces the standalone runner's locally measured
        # scale with the controller fixture value passed to test_script.
        expected_runner_environment = dict(environment)
        for recorder_key in (hermeticity_dependency_recording.DEPENDENCY_RECORD_ENV,
                             hermeticity_pytest_runner.RUNNER_DEPENDENCY_MAP_ENV,
                             isolated_sqlite_audit.COVERAGE_DATA_FILE_ENVIRONMENT_KEY,
                             "COVERAGE_PROCESS_CONFIG"):
            expected_runner_environment.pop(recorder_key, None)
        expected_runner_environment["COVERAGE_PROCESS_START"] = hermeticity_pytest_runner.RCFILE
        expected_runner_environment[chunked_suite.RUNNER_BUDGET_SCALE_ENV] = str(
            hermeticity_pytest_runner.MIN_RUNNER_SCALE)
        runner_environment = runner_child.call_args.args[1]
        shim_directory = runner_environment[hermeticity_dependency_recording.DEPENDENCY_PROCESS_DIR_ENV]
        assert Path(shim_directory).resolve().is_relative_to(Path(scratch_tmpdir).resolve())
        previous_directory = environment.get(hermeticity_dependency_recording.DEPENDENCY_PROCESS_DIR_ENV)
        previous_path = environment.get("PYTHONPATH", "").split(os.pathsep)
        retained_path = (entry for entry in previous_path if entry and (
            not previous_directory or Path(entry).resolve() != Path(previous_directory).resolve()))
        expected_runner_environment["PYTHONPATH"] = os.pathsep.join((shim_directory, *retained_path))
        expected_runner_environment[hermeticity_dependency_recording.DEPENDENCY_PROCESS_DIR_ENV] = shim_directory
        expected_runner_environment[hermeticity_dependency_recording.DEPENDENCY_BYTECODE_ENV] = (
            hermeticity_dependency_recording.DEPENDENCY_BYTECODE_DISABLED)
        expected_runner_environment[hermeticity_dependency_recording.DEPENDENCY_COVERAGE_ROOT_ENV] = str(
            hermeticity_dependency_recording.DEPENDENCY_REPO_ROOT)
        expected_runner_environment[hermeticity_dependency_recording.DEPENDENCY_COVERAGE_DATA_ENV] = str(
            Path(shim_directory) / hermeticity_dependency_recording.DEPENDENCY_COVERAGE_DATA_NAME)
        expected_runner_environment[hermeticity_dependency_recording.DEPENDENCY_COVERAGE_CONFIG_ENV] = str(
            Path(hermeticity_dependency_recording.__file__).with_name(
                hermeticity_dependency_recording.DEPENDENCY_COVERAGE_CONFIG_NAME))
        assert expected_runner_environment.items() <= runner_environment.items()
        for broken_key in (*chunked_suite.GATE_ISOLATED_HOME_ENV_NAMES,
                           chunked_suite.GATE_STATE_HOME_ENV_NAME,
                           chunked_suite.GATE_ISOLATED_TMPDIR_ENV_NAME,
                           chunked_suite.GATE_TEST_ISOLATED_ENV, config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY):
            broken_environment = dict(environment)
            broken_environment.pop(broken_key)
            try:
                chunked_suite.validate_gate_child_environment(broken_environment, scratch_home, scratch_tmpdir)
            except chunked_suite.GateTestEnvironmentError:
                pass
            else:
                raise AssertionError(f"missing {broken_key} accepted")
        escaped_environment = dict(environment)
        escaped_environment["HOME"] = str(Path(scratch_home).parent)
        try:
            chunked_suite.validate_gate_child_environment(escaped_environment, scratch_home, scratch_tmpdir)
        except chunked_suite.GateTestEnvironmentError:
            pass
        else:
            raise AssertionError("escaped HOME accepted")
    with patch.dict(os.environ, {config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY: config.CLI_TEST_OFFLINE_ENABLED_VALUE}):
        for cli_attempt in (config.refuse_isolated_cli_launch, lambda: config.lane_exec_env(None)):
            try:
                cli_attempt()
            except config.IsolatedCliLaunchError:
                pass
            else:
                raise AssertionError("isolated CLI launch accepted")
    with patch.dict(os.environ):
        os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
        config.refuse_isolated_cli_launch()
        assert config.lane_exec_env(None) == config.lane_plan_env()
    assert Path(conv._DEFAULT_TDIR).is_relative_to(Path(os.environ["HOME"]))
    print("[OK] shared gate isolation, transcript HOME root, and CLI barrier")


def verify_runner_preserves_verified_outer_dependency_coverage():
    with tempfile.TemporaryDirectory(dir=chunked_suite.GATE_SHORT_TMPDIR_BASE) as record_dir:
        recorded_env = hermeticity_dependency_recording.dependency_recording_environment(os.environ, record_dir)
        active_config = SimpleNamespace(config_file=recorded_env["COVERAGE_PROCESS_START"])
        coverage_module = SimpleNamespace(Coverage=SimpleNamespace(
            current=lambda: SimpleNamespace(config=active_config)))
        with patch.dict(os.environ, recorded_env, clear=True), patch.dict(sys.modules, {
                hermeticity_dependency_recording.DEPENDENCY_MODULE_NAME: hermeticity_dependency_recording,
                "coverage": coverage_module,
        }), patch.object(hermeticity_pytest_runner, "COVERAGE", True), \
                patch.object(hermeticity_pytest_runner, "time", private_module_time(
                        hermeticity_pytest_runner, monotonic=Mock(return_value=HERMETICITY_CLOCK_ORIGIN))), \
                patch.object(hermeticity_pytest_runner, "run_runner_subprocess", return_value=(SimpleNamespace(
                    returncode=HERMETICITY_SUCCESS_RETURN_CODE, stdout="", stderr=""), os.getpid())) as runner_child:
            hermeticity_pytest_runner.test_script(__file__, hermeticity_pytest_runner.MIN_RUNNER_SCALE)
            assert runner_child.call_args.args[1]["COVERAGE_PROCESS_START"] == recorded_env[
                "COVERAGE_PROCESS_START"]
            changed_env = dict(recorded_env, COVERAGE_PROCESS_START=hermeticity_pytest_runner.RCFILE)
            assert not hermeticity_pytest_runner.runner_has_verified_dependency_recorder(changed_env)


if __name__ == "__main__":
    verify_runner_child_drops_inherited_gate_disable()
    verify_child_never_receives_a_vendor_credential()
    verify_chunked_child_home_and_scheduler_roots()
    verify_hermeticity_with_inherited_coverage_data_path()
    verify_gate_hermeticity_isolation_contract()
    verify_runner_preserves_verified_outer_dependency_coverage()
