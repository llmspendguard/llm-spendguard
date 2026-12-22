"""Remote installs must use the interpreter whose prefix was checked."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-remote-binding-")
import os
from pathlib import Path
import subprocess
import tempfile

from spendguard.platform import remote

REPOSITORY = Path(__file__).resolve().parents[1]
PIN_MARKER = ".spendguard-version-pin"
PIN_FIXTURE_VERSION = "1.0"


def test_remote_installs_bind_pip_to_probed_interpreter():
    with tempfile.TemporaryDirectory(prefix="sg-remote-binding-") as scratch:
        root = Path(scratch)
        pinned_bin = root / "pinned" / "bin"
        python_bin = root / "interpreter" / "bin"
        pinned_bin.mkdir(parents=True)
        python_bin.mkdir(parents=True)
        (pinned_bin.parent / PIN_MARKER).write_text(PIN_FIXTURE_VERSION)
        calls = root / "calls"
        for path, body in ((pinned_bin / "pip", 'echo wrong-pip >> "$TEST_CALLS"'),
                           (pinned_bin / "spendguard", 'exit 0'),
                           (python_bin / "python3", 'if [ "$1" = "-m" ]; then echo interpreter-pip >> "$TEST_CALLS"; exit 0; fi\nif [ "$2" = "import spendguard" ]; then exit 1; fi\ncase "$2" in *"sys.exit(1)"*) exit 1;; esac\nexit 0')):
            path.write_text("#!/bin/sh\n" + body + "\n")
            path.chmod(0o755)
        home = root / "home"
        home.mkdir()
        env = dict(os.environ, HOME=str(home), SPENDGUARD_HOME=str(home / "sg"),
                   PYTHONUSERBASE=str(home / "user"), TEST_CALLS=str(calls),
                   SPENDGUARD_SAAS_KEY=root.name, OPENAI_API_KEY=root.name,
                   PATH=str(pinned_bin) + os.pathsep + str(python_bin) + os.pathsep + os.defpath)
        commands = (["bash", str(REPOSITORY / "scripts/bootstrap-remote.sh")],
                    ["/bin/sh", "-c", remote.onstart_snippet(home=str(home / "sg"))])
        failures = []

        for command in commands:
            calls.unlink(missing_ok=True)
            result = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, check=False)
            observed = calls.read_text() if calls.exists() else ""
            if "interpreter-pip" not in observed or "wrong-pip" in observed:
                failures.append((command, observed, result.stderr))
        assert not failures, failures


if __name__ == "__main__":
    test_remote_installs_bind_pip_to_probed_interpreter()
