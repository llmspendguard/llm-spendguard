"""Remote startup must not install into a pinned active scratch virtualenv."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-test-remote-pin-")
import os
from pathlib import Path
import subprocess
import tempfile
import venv

from spendguard.platform import remote

REMOTE_PIN_MARKER = ".spendguard-version-pin"
REMOTE_VALID_PIN = "1.2.3"
REMOTE_MALFORMED_PIN = "invalid version\nextra"


def test_remote_onstart_respects_active_venv_pin():
    with tempfile.TemporaryDirectory(prefix="sg-remote-pin-") as scratch:
        root = Path(scratch)
        consumer = root / "venv"
        venv.EnvBuilder(with_pip=False).create(consumer)
        binary = consumer / "bin"
        pip_log = root / "pip.log"
        pip = binary / "pip"
        pip.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$PIN_TEST_PIP_LOG"\n')
        pip.chmod(0o755)
        pip_package = root / "modules" / "pip"
        pip_package.mkdir(parents=True)
        (pip_package / "__init__.py").write_text("")
        (pip_package / "__main__.py").write_text(
            'import os\nfrom pathlib import Path\nPath(os.environ["PIN_TEST_PIP_LOG"]).write_text("invoked")\n')
        command = binary / "spendguard"
        command.write_text('#!/bin/sh\nexit 0\n')
        command.chmod(0o755)
        environment = dict(os.environ, HOME=str(root), SPENDGUARD_HOME=str(root / "sg"),
                           PYTHONUSERBASE=str(root / "user"), VIRTUAL_ENV=str(consumer),
                           PYTHONPATH=str(pip_package.parent), PYTHONNOUSERSITE="1", PIN_TEST_PIP_LOG=str(pip_log),
                           PATH=str(binary) + os.pathsep + os.defpath)
        snippet = remote.onstart_snippet(home=str(root / "sg"))
        marker = consumer / REMOTE_PIN_MARKER
        failures = []
        for content in (REMOTE_VALID_PIN, REMOTE_MALFORMED_PIN):
            pip_log.unlink(missing_ok=True)
            marker.write_text(content)
            result = subprocess.run(["/bin/sh", "-c", snippet], env=environment,
                                    capture_output=True, text=True, check=False)
            if pip_log.exists():
                failures.append((content, "pip invoked", pip_log.read_text()))
            if "pin" not in (result.stdout + result.stderr).lower():
                failures.append((content, "pin not reported", result.stdout, result.stderr))
            if marker.read_text() != content:
                failures.append((content, "marker modified"))
        pip_log.unlink(missing_ok=True)
        marker.unlink()
        subprocess.run(["/bin/sh", "-c", snippet], env=environment,
                       capture_output=True, text=True, check=False)
        assert pip_log.exists(), "fixture must observe the unpinned installation path"
        assert not failures, failures


def test_remote_onstart_refuses_when_pin_probe_fails():
    with tempfile.TemporaryDirectory(prefix="sg-remote-probe-") as scratch:
        root = Path(scratch)
        for command, body in (("python3", "exit 2"),
                              ("pip", 'printf invoked > "$PIN_TEST_PIP_LOG"'),
                              ("spendguard", "exit 0")):
            executable = root / command
            executable.write_text("#!/bin/sh\n" + body + "\n")
            executable.chmod(0o755)
        pip_log = root / "pip.log"
        environment = dict(os.environ, HOME=str(root), SPENDGUARD_HOME=str(root / "sg"),
                           PYTHONUSERBASE=str(root / "user"), PIN_TEST_PIP_LOG=str(pip_log),
                           PATH=str(root) + os.pathsep + os.defpath)
        result = subprocess.run(["/bin/sh", "-c", remote.onstart_snippet(home=str(root / "sg"))],
                                env=environment, capture_output=True, text=True, check=False)
        assert not pip_log.exists(), "a failed pin probe must not install"
        assert "pin" in (result.stdout + result.stderr).lower()


def test_remote_onstart_preserves_dangling_pin_marker():
    with tempfile.TemporaryDirectory(prefix="sg-remote-dangling-pin-") as scratch:
        root = Path(scratch)
        consumer = root / "venv"
        venv.EnvBuilder(with_pip=False).create(consumer)
        binary = consumer / "bin"
        (consumer / REMOTE_PIN_MARKER).symlink_to(root / "missing-pin-target")
        for command, body in (("pip", 'printf invoked > "$PIN_TEST_PIP_LOG"'),
                              ("spendguard", "exit 0")):
            executable = binary / command
            executable.write_text("#!/bin/sh\n" + body + "\n")
            executable.chmod(0o755)
        pip_log = root / "pip.log"
        environment = dict(os.environ, HOME=str(root), SPENDGUARD_HOME=str(root / "sg"),
                           PYTHONUSERBASE=str(root / "user"), PYTHONPATH="", PYTHONNOUSERSITE="1",
                           PIN_TEST_PIP_LOG=str(pip_log), PATH=str(binary) + os.pathsep + os.defpath)
        result = subprocess.run(["/bin/sh", "-c", remote.onstart_snippet(home=str(root / "sg"))],
                                env=environment, capture_output=True, text=True, check=False)
        assert not pip_log.exists(), "a dangling pin marker must not permit installation"
        assert "pin" in (result.stdout + result.stderr).lower()


if __name__ == "__main__":
    test_remote_onstart_respects_active_venv_pin()
    test_remote_onstart_refuses_when_pin_probe_fails()
    test_remote_onstart_preserves_dangling_pin_marker()
