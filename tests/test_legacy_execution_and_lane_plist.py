"""Exercise legacy module execution and the isolated lane drainer declaration."""

import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile

from spendguard.platform.launchd_labels import LANE_DRAIN_LAUNCHD_LABEL

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
LANE_INSTALLER = REPOSITORY_ROOT / "scripts" / "lane" / "install_lane_drainer.sh"
LEGACY_CLI_MODULE = "spendguard.cli"
CURRENT_CLI_MODULE = "spendguard.interface.cli"
MODULE_SWITCH = "-m"

with tempfile.TemporaryDirectory() as temporary_directory:
    isolated_home = Path(temporary_directory)
    environment = os.environ.copy()
    environment["HOME"] = str(isolated_home)
    environment["SPENDGUARD_HOME"] = str(isolated_home / "spendguard")
    executable_directory = isolated_home / "bin"
    executable_directory.mkdir()
    launchctl = executable_directory / "launchctl"
    launchctl.write_text("#!/bin/sh\nexit 0\n")
    launchctl.chmod(0o755)
    environment["PATH"] = os.pathsep.join((str(executable_directory), environment["PATH"]))
    execution = subprocess.run(
        [sys.executable, MODULE_SWITCH, LEGACY_CLI_MODULE, "--help"],
        env=environment, capture_output=True, text=True, check=False,
    )
    subprocess.run([str(LANE_INSTALLER)], env=environment, check=True, capture_output=True, text=True)
    plist_path = isolated_home / "Library" / "LaunchAgents" / f"{LANE_DRAIN_LAUNCHD_LABEL}.plist"
    with plist_path.open("rb") as plist_file:
        arguments = plistlib.load(plist_file)["ProgramArguments"]
    assert arguments[1:3] == [MODULE_SWITCH, CURRENT_CLI_MODULE], arguments
    assert execution.returncode == 0, execution.stderr
    assert execution.stdout

print("[OK] legacy module execution and lane drainer plist")
