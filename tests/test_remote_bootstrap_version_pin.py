"""The standalone remote bootstrap must not install into a pinned interpreter."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-remote-pin-")

import os
from pathlib import Path
import subprocess
import tempfile
import venv

PIN_MARKER = ".spendguard-version-pin"
PIN_VERSION = "1.2.3"
TEST_SECRET = "scratch-only"
REPOSITORY = Path(__file__).resolve().parents[1]


def test_remote_bootstrap_preserves_pinned_venv():
    with tempfile.TemporaryDirectory(prefix="sg-remote-pin-") as temporary:
        root = Path(temporary)
        environment = root / "environment"
        venv.EnvBuilder(with_pip=False).create(environment)
        (environment / PIN_MARKER).write_text(PIN_VERSION, encoding="utf-8")
        calls = root / "calls"
        for name in ("pip", "spendguard"):
            executable = environment / "bin" / name
            executable.write_text('#!/bin/sh\nprintf "%s %s\\n" "$(basename "$0")" "$*" >> "$TEST_CALLS"\n', encoding="utf-8")
            executable.chmod(0o755)
        home = root / "home"
        home.mkdir()
        env = os.environ.copy()
        env.update({"HOME": str(home), "SPENDGUARD_HOME": str(home / "sg"),
                    "PYTHONUSERBASE": str(home / "user"), "PATH": str(environment / "bin") + os.pathsep + env["PATH"],
                    "TEST_CALLS": str(calls), "SPENDGUARD_SAAS_KEY": TEST_SECRET,
                    "OPENAI_API_KEY": TEST_SECRET, "SPENDGUARD_NO_AUTOINSTALL": "1"})
        result = subprocess.run(["bash", str(REPOSITORY / "scripts/bootstrap-remote.sh")],
                                cwd=root, env=env, text=True, capture_output=True, check=False)
        assert result.returncode == 0, result.stdout + result.stderr
        commands = calls.read_text(encoding="utf-8")
        assert "pip " not in commands, commands
        assert "install-hook" not in commands, commands
        assert "doctor" in commands, commands
        assert (environment / PIN_MARKER).read_text(encoding="utf-8") == PIN_VERSION
        assert str(environment) in result.stdout and "pinned" in result.stdout.lower(), result.stdout


def test_remote_bootstrap_refuses_unreadable_pin_state():
    with tempfile.TemporaryDirectory(prefix="sg-remote-pin-probe-") as temporary:
        root = Path(temporary)
        environment = root / "environment"
        venv.EnvBuilder(with_pip=False).create(environment)
        python = environment / "bin" / "python3"
        python.unlink()
        python.write_text("#!/bin/sh\nexit 23\n", encoding="utf-8")
        python.chmod(0o755)
        calls = root / "calls"
        pip = environment / "bin" / "pip"
        pip.write_text('#!/bin/sh\ntouch "$TEST_CALLS"\n', encoding="utf-8")
        pip.chmod(0o755)
        guard = environment / "bin" / "spendguard"
        guard.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        guard.chmod(0o755)
        env = os.environ.copy()
        env.update({"HOME": str(root), "SPENDGUARD_HOME": str(root / "sg"),
                    "PYTHONUSERBASE": str(root / "user"), "PATH": str(environment / "bin") + os.pathsep + env["PATH"],
                    "TEST_CALLS": str(calls), "SPENDGUARD_SAAS_KEY": TEST_SECRET,
                    "OPENAI_API_KEY": TEST_SECRET})
        result = subprocess.run(["bash", str(REPOSITORY / "scripts/bootstrap-remote.sh")],
                                cwd=root, env=env, text=True, capture_output=True, check=False)
        assert result.returncode != 0, result.stdout + result.stderr
        assert not calls.exists(), "pip was invoked after the pin probe failed"


def test_remote_bootstrap_refuses_marker_stat_error():
    with tempfile.TemporaryDirectory(prefix="sg-remote-pin-stat-") as temporary:
        root = Path(temporary)
        environment = root / "environment"
        venv.EnvBuilder(with_pip=False).create(environment)
        calls = root / "calls"
        for name in ("pip", "spendguard"):
            executable = environment / "bin" / name
            executable.write_text('#!/bin/sh\ntouch "$TEST_CALLS"\n', encoding="utf-8")
            executable.chmod(0o755)
        startup = root / "startup"
        startup.mkdir()
        (startup / "sitecustomize.py").write_text(
            "import errno, pathlib\n"
            "_original_stat = pathlib.Path.stat\n"
            "def _stat_with_pin_error(self, *args, **kwargs):\n"
            "    if self.name == " + repr(PIN_MARKER) + ":\n"
            "        raise OSError(errno.ELOOP, 'scratch marker stat error')\n"
            "    return _original_stat(self, *args, **kwargs)\n"
            "pathlib.Path.stat = _stat_with_pin_error\n", encoding="utf-8")
        env = os.environ.copy()
        env.update({"HOME": str(root), "SPENDGUARD_HOME": str(root / "sg"),
                    "PYTHONUSERBASE": str(root / "user"), "PATH": str(environment / "bin") + os.pathsep + env["PATH"],
                    "PYTHONPATH": str(startup), "TEST_CALLS": str(calls), "SPENDGUARD_SAAS_KEY": TEST_SECRET,
                    "OPENAI_API_KEY": TEST_SECRET})
        result = subprocess.run(["bash", str(REPOSITORY / "scripts/bootstrap-remote.sh")],
                                cwd=root, env=env, text=True, capture_output=True, check=False)
        assert result.returncode != 0, result.stdout + result.stderr
        assert not calls.exists(), "startup installation ran after marker stat failed"


if __name__ == "__main__":
    test_remote_bootstrap_preserves_pinned_venv()
    test_remote_bootstrap_refuses_unreadable_pin_state()
    test_remote_bootstrap_refuses_marker_stat_error()
    print("standalone remote bootstrap preserves pinned venv")
