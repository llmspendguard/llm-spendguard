"""A timed-out consumer pip install is retried and remains a named failure."""
import subprocess
import sys
import tempfile
from pathlib import Path

from spendguard.platform import setup

PIP_TIMEOUT_SECONDS = 0.5
PIP_SLOW_SECONDS = 2
EXPECTED_ATTEMPTS = 2
FIXTURE_VERSION = "1.0"


def guard_distribution_pip_timeout_retry():
    with tempfile.TemporaryDirectory() as directory:
        state = Path(directory) / "attempts"
        always = Path(directory) / "always"
        script = Path(directory) / "fake_python"
        script.write_text(
            f"#!{sys.executable}\n"
            "import pathlib, time\n"
            f"state = pathlib.Path({str(state)!r})\n"
            f"always = pathlib.Path({str(always)!r})\n"
            "attempts = int(state.read_text()) if state.exists() else 0\n"
            "state.write_text(str(attempts + 1))\n"
            "if attempts == 0 or always.exists():\n"
            f"    time.sleep({PIP_SLOW_SECONDS!r})\n"
        )
        script.chmod(0o755)
        setup.refresh_consumer_wheel_package(script, directory, FIXTURE_VERSION, PIP_TIMEOUT_SECONDS)
        assert int(state.read_text()) == EXPECTED_ATTEMPTS
        state.unlink()
        always.touch()
        try:
            setup.refresh_consumer_wheel_package(script, directory, FIXTURE_VERSION, PIP_TIMEOUT_SECONDS)
        except RuntimeError as exc:
            assert "retryable" in str(exc) and isinstance(exc.__cause__, subprocess.TimeoutExpired)
        else:
            raise AssertionError("exhausted timeout should be named retryable")
        assert int(state.read_text()) == EXPECTED_ATTEMPTS


if __name__ == "__main__":
    guard_distribution_pip_timeout_retry()
    print("distribution pip timeout retry: PASS")
