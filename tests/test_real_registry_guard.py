"""Exercise per-child registry attribution without touching the live registry."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-real-registry-guard-")
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.test import chunked_suite  # noqa: E402
from spendguard.config import DEFAULT_SPENDGUARD_HOME  # noqa: E402

REGISTRY_PROBE_ENV = "SPENDGUARD_REGISTRY_ATTRIBUTION_PROBE"
REGISTRY_PROBE_ENABLED = "1"
REGISTRY_CLEAN_PROBE = "clean"
REGISTRY_FILENAME = "fleet.db"
REGISTRY_REGISTER_PROBE = "from spendguard.platform.fleet import register_enforcing_interpreter; assert register_enforcing_interpreter()"


def verify_test_registry_write_attribution():
    os.environ[REGISTRY_PROBE_ENV] = REGISTRY_PROBE_ENABLED
    try:
        with patch.object(chunked_suite, "assert_no_home_fleet_registry", lambda home: None):
            assert chunked_suite._run_one(__file__, 1)[0] == 0
        print("PASS: old missing per-child guard accepts the deliberate write")
        try:
            chunked_suite._run_one(__file__, 1)
        except AssertionError as error:
            assert "outside SPENDGUARD_HOME" in str(error)
            print("PASS: child HOME registry write rejected")
        else:
            raise AssertionError("child HOME registry write escaped guard")
    finally:
        os.environ.pop(REGISTRY_PROBE_ENV, None)


def verify_external_registry_change_ignored():
    with tempfile.TemporaryDirectory() as root:
        external_registry = Path(root) / REGISTRY_FILENAME
        external_registry.touch()
        stop = Path(root) / "stop"
        writer_code = ("import pathlib,sys\n"
                       "target,stop=map(pathlib.Path,sys.argv[1:3])\n"
                       "target.write_text(sys.argv[3]); print('ready', flush=True)\n"
                       "while not stop.exists(): target.write_text(sys.argv[3])\n")
        writer = subprocess.Popen([sys.executable, "-c", writer_code, str(external_registry),
                                   str(stop), REGISTRY_PROBE_ENABLED], stdout=subprocess.PIPE, text=True)
        assert writer.stdout.readline().strip() == "ready"
        try:
            os.environ[REGISTRY_PROBE_ENV] = REGISTRY_CLEAN_PROBE
            result = chunked_suite._run_one(__file__, 1)
            assert result[0] == 0, result
        finally:
            stop.touch()
            os.environ.pop(REGISTRY_PROBE_ENV, None)
            assert writer.wait() == 0
        assert external_registry.read_text() == REGISTRY_PROBE_ENABLED
    print("PASS: external scratch registry write ignored")


def verify_runner_registration_isolation():
    """Exercise actual fleet registration, including a deliberately unisolated mutation."""
    with tempfile.TemporaryDirectory() as root:
        root_path = Path(root)
        operator_home = root_path / "operator"
        scratch_home = root_path / "child"
        scratch_tmpdir = root_path / "tmp"
        for directory in (operator_home, scratch_home, scratch_tmpdir):
            directory.mkdir()
        operator_registry = operator_home / REGISTRY_FILENAME
        with patch.dict(os.environ, {"SPENDGUARD_HOME": str(operator_home)}):
            child_env = chunked_suite._child_env(str(scratch_home), str(scratch_tmpdir), 1)
        subprocess.run([sys.executable, "-c", REGISTRY_REGISTER_PROBE], env=child_env, check=True)
        assert (scratch_home / chunked_suite.GATE_STATE_HOME_DIRECTORY_NAME / REGISTRY_FILENAME).exists()
        assert not operator_registry.exists(), "isolated test grew the operator registry"

        # Mutation proof: removing the isolation sends the same real registration to operator state.
        child_env[chunked_suite.GATE_STATE_HOME_ENV_NAME] = str(operator_home)
        try:
            chunked_suite.validate_gate_child_environment(child_env, str(scratch_home), str(scratch_tmpdir))
        except chunked_suite.GateTestEnvironmentError:
            pass
        else:
            raise AssertionError("unisolated child environment escaped validation")
        subprocess.run([sys.executable, "-c", REGISTRY_REGISTER_PROBE], env=child_env, check=True)
        assert operator_registry.exists(), "unisolated mutation did not reproduce registry pollution"
    print("PASS: real registration isolated; unisolated mutation grows operator registry and is rejected")


if __name__ == "__main__":
    if os.environ.get(REGISTRY_PROBE_ENV) == REGISTRY_PROBE_ENABLED:
        target = Path.home() / DEFAULT_SPENDGUARD_HOME.name / REGISTRY_FILENAME
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch()
    elif os.environ.get(REGISTRY_PROBE_ENV) == REGISTRY_CLEAN_PROBE:
        pass
    else:
        verify_test_registry_write_attribution()
        verify_external_registry_change_ignored()
        verify_runner_registration_isolation()
