"""Exercise per-child registry attribution without touching the live registry."""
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
