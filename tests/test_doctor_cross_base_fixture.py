"""A real venv on a second Python base must not be confused with a registered consumer."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-doctor-cross-base-fixture-")
import os
import shutil
import site
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def probe_python_base_prefix(executable):
    """Ask an interpreter for its own base prefix."""
    probe = subprocess.run([str(executable), "-c", "import sys; print(sys.base_prefix)"],
                           capture_output=True, text=True, check=False)
    return Path(probe.stdout.strip()).resolve() if probe.returncode == 0 and probe.stdout.strip() else None


def locate_distinct_python_base_executable(root):
    """Return a real interpreter whose base prefix differs from this one's.

    First choice: a copy of this interpreter with its own prefix that shares the standard library. On a
    relocatable (standalone) build, which is what CI runners have, this gives a distinct base even with
    only one Python installed. A macOS framework build resolves its prefix from the framework bundle, not from
    the executable path, so the copy keeps the original base. In that case the host's installed `python3`
    is the second base. Both candidates are probed, and only a verified distinct base is returned.
    """
    other_prefix = root / "other-base"
    other_bin = other_prefix / "bin"
    other_bin.mkdir(parents=True)
    copied_base = other_bin / Path(sys._base_executable).name
    shutil.copy2(sys._base_executable, copied_base)
    (other_prefix / "lib").symlink_to(Path(sys.base_prefix) / "lib", target_is_directory=True)
    own_prefix = Path(sys.base_prefix).resolve()
    candidates = (copied_base, shutil.which("python3"))
    for candidate in candidates:
        if candidate and probe_python_base_prefix(candidate) not in (None, own_prefix):
            return Path(candidate)
    raise AssertionError(f"fixture could not obtain a distinct Python base from {candidates}")


def guard_doctor_distinguishes_cross_base_consumer():
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        other_base = locate_distinct_python_base_executable(root)
        venv = root / "doctor-venv"
        subprocess.run([str(other_base), "-m", "venv", str(venv)], check=True, capture_output=True, text=True)
        doctor_python = venv.resolve() / "bin" / "python"
        env = os.environ.copy()
        env.update({"SPENDGUARD_HOME": str(root / "home"), "SPENDGUARD_TEST_ISOLATED": "1",
                    "SPENDGUARD_NO_AUTOINSTALL": "1", "GATE_DISABLE": "1",
                    "PYTHONPATH": os.pathsep.join([str(Path(__file__).resolve().parents[1] / "src"),
                                                   *site.getsitepackages()])})
        # The registered interpreter is real and comes from the other base; the fixture
        # supplies a stale wheel state so this test needs no package installation or network.
        payload = '''
import sys
from unittest.mock import MagicMock, patch
from spendguard import gate
from spendguard.platform import fleet
consumer = sys.argv[1]
db = MagicMock()
db.execute.return_value.fetchall.return_value = [(consumer, consumer)]
with patch.object(fleet, "_fleet_db", return_value=db), patch.object(fleet, "_consumer_install_state", return_value={"state": "noneditable_pinned", "metadata_version": None}):
    gate._cli("doctor")
'''
        result = subprocess.run([str(doctor_python), "-c", payload, sys.executable], env=env,
                                capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        assert f"python    : {doctor_python}" in result.stdout, result.stdout
        fleet_lines = [line for line in result.stdout.splitlines() if "fleet consumer" in line]
        assert len(fleet_lines) == 1, result.stdout
        assert sys.executable in fleet_lines[0], fleet_lines[0]
        assert f"{sys.executable} -m pip install --upgrade" in fleet_lines[0], fleet_lines[0]
        assert "install -e" not in fleet_lines[0], fleet_lines[0]


if __name__ == "__main__":
    guard_doctor_distinguishes_cross_base_consumer()
    print("GREEN: doctor identifies its cross-base venv and labels the registered wheel consumer")
