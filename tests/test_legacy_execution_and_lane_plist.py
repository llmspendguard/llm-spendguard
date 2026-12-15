"""Exercise legacy module execution and the isolated lane drainer declaration."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-legacy-execution-and-lane-plist-")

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
    plist_path = isolated_home / f"{LANE_DRAIN_LAUNCHD_LABEL}.plist"
    environment["SPENDGUARD_LANE_RENDER_PLIST"] = str(plist_path)
    environment["VIRTUAL_ENV"] = str(Path(sys.executable).parent.parent)
    # Defense in depth: if render-only mode ever regresses, the installer must still never reach the real launchd
    # domain (launchctl ignores HOME, so a temp plist with the production label would replace the real agent).
    launchctl_sentinel = isolated_home / "launchctl_was_called"
    fake_launchctl_directory = isolated_home / "bin"
    fake_launchctl_directory.mkdir()
    fake_launchctl = fake_launchctl_directory / "launchctl"
    fake_launchctl.write_text(f"#!/bin/sh\ntouch '{launchctl_sentinel}'\nexit 0\n")
    fake_launchctl.chmod(0o755)
    environment["PATH"] = os.pathsep.join((str(fake_launchctl_directory), environment["PATH"]))
    execution = subprocess.run(
        [sys.executable, MODULE_SWITCH, LEGACY_CLI_MODULE, "--help"],
        env=environment, capture_output=True, text=True, check=False,
    )
    dispatch = subprocess.run(
        [sys.executable, MODULE_SWITCH, LEGACY_CLI_MODULE, "fleet", "--json"],
        env=environment, capture_output=True, text=True, check=False,
    )
    assert dispatch.returncode == 0, dispatch.stderr
    rendered = subprocess.run([str(LANE_INSTALLER)], env=environment, capture_output=True, text=True)
    assert rendered.returncode == 0, rendered.stderr
    assert not (isolated_home / "Library").exists()
    assert not launchctl_sentinel.exists(), "render-only installer must not contact launchd"
    with plist_path.open("rb") as plist_file:
        arguments = plistlib.load(plist_file)["ProgramArguments"]
    assert arguments[1:3] == [MODULE_SWITCH, CURRENT_CLI_MODULE], arguments
    assert Path(arguments[0]).parent == Path(sys.executable).parent, arguments
    assert Path(arguments[0]).parent.parent == Path(sys.prefix), arguments
    assert os.path.samefile(arguments[0], sys.executable), arguments
    assert execution.returncode == 0, execution.stderr
    assert execution.stdout

print("[OK] legacy module execution and lane drainer plist")
