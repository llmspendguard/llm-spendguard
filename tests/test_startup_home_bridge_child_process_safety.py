"""Protect startup-home ownership across interpreter processes."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-bridge-child-safety-")

import os
import pathlib
import subprocess
import sys
import tempfile

from _pytest_fixture_bridge import run_pytest_style


BRIDGE_TESTS_DIR = str(pathlib.Path(__file__).resolve().parent)
BRIDGE_HOME_ENV = "SPENDGUARD_BRIDGE_OWNED_STARTUP_HOME"
BRIDGE_PID_ENV = "SPENDGUARD_BRIDGE_OWNED_STARTUP_HOME_PID"
BRIDGE_CHILD_ALIGN = "from _pytest_fixture_bridge import align_test_startup_home; align_test_startup_home(prefix='sg-child-')"


def bridge_safety_child_env(home, owner_pid):
    env = os.environ.copy()
    env.update(HOME=str(home), SPENDGUARD_HOME=str(home), PYTHONPATH=BRIDGE_TESTS_DIR,
               **{BRIDGE_HOME_ENV: str(home), BRIDGE_PID_ENV: str(owner_pid)})
    return env


def test_bridge_import_without_site_packages():
    with tempfile.TemporaryDirectory(prefix="sg-bridge-import-") as home:
        result = subprocess.run([sys.executable, "-S", "-c", "import _pytest_fixture_bridge"],
                                env=bridge_safety_child_env(home, os.getpid()), capture_output=True, text=True)
        assert result.returncode == 0, result.stderr


def test_bridge_child_preserves_parent_owned_home():
    with tempfile.TemporaryDirectory(prefix="sg-bridge-parent-") as root:
        home = pathlib.Path(root) / "home"
        home.mkdir()
        for startup_flags in ([], ["-S"]):
            result = subprocess.run([sys.executable, *startup_flags, "-c", BRIDGE_CHILD_ALIGN],
                                    env=bridge_safety_child_env(home, os.getpid()), capture_output=True, text=True)
            assert result.returncode == 0, result.stderr
            assert home.is_dir(), "child removed its parent's startup home"


def test_bridge_owner_removes_home_on_exit():
    with tempfile.TemporaryDirectory(prefix="sg-bridge-owner-") as root:
        home = pathlib.Path(root) / "home"
        home.mkdir()
        child_code = ("import os; os.environ[" + repr(BRIDGE_PID_ENV) + "] = str(os.getpid()); "
                      + BRIDGE_CHILD_ALIGN)
        result = subprocess.run([sys.executable, "-c", child_code],
                                env=bridge_safety_child_env(home, os.getpid()), capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        assert not home.exists(), "owner did not remove its startup home"


if __name__ == "__main__":
    sys.exit(run_pytest_style(globals()))
