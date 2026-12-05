"""A real venv on a second Python base must not be confused with a registered consumer."""
import os
import shutil
import site
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def guard_doctor_distinguishes_cross_base_consumer():
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        # Give a copy of this interpreter its own base while sharing its standard
        # library. This works even when the runner has only one Python installed.
        other_prefix = root / "other-base"
        other_bin = other_prefix / "bin"
        other_bin.mkdir(parents=True)
        other_base = other_bin / Path(sys._base_executable).name
        shutil.copy2(sys._base_executable, other_base)
        (other_prefix / "lib").symlink_to(Path(sys.base_prefix) / "lib", target_is_directory=True)
        base_probe = "import sys; print(sys.base_prefix)"
        actual_prefix = subprocess.check_output([str(other_base), "-c", base_probe], text=True).strip()
        assert Path(actual_prefix).resolve() == other_prefix.resolve(), "fixture failed to construct a distinct Python base"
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
