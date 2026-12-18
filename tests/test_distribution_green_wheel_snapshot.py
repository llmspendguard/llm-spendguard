"""A wheel must be built from the promoted Git tree, not the checkout."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-green-wheel-snapshot-")
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from spendguard.platform import distribution

GREEN_SNAPSHOT_VERSION = "8.7.6"
GREEN_SNAPSHOT_POLICY = {"install_timeout_s": 30}
GREEN_SNAPSHOT_TRACKED = "tracked.txt"
GREEN_SNAPSHOT_UNTRACKED = "untracked.txt"
GREEN_SNAPSHOT_ORIGINAL = "promoted content"
GREEN_SNAPSHOT_DIRTY = "dirty content"


def test_distribution_green_wheel_uses_committed_tree():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        checkout = root / "checkout"
        checkout.mkdir()
        subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        tracked = checkout / GREEN_SNAPSHOT_TRACKED
        tracked.write_text(GREEN_SNAPSHOT_ORIGINAL)
        subprocess.run(["git", "-C", str(checkout), "add", GREEN_SNAPSHOT_TRACKED], check=True)
        subprocess.run(["git", "-C", str(checkout), "-c", "user.name=fixture", "-c",
                        "user.email=fixture@example.invalid", "commit", "-qm", "fixture"], check=True)
        sha = subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip()
        tracked.write_text(GREEN_SNAPSHOT_DIRTY)
        (checkout / GREEN_SNAPSHOT_UNTRACKED).write_text(GREEN_SNAPSHOT_DIRTY)
        target = {"sha": sha, "version": GREEN_SNAPSHOT_VERSION}
        real_run = subprocess.run

        def green_snapshot_build(command, **kwargs):
            if command[0] != distribution.sys.executable:
                return real_run(command, **kwargs)
            source = Path(command[-1])
            assert (source / GREEN_SNAPSHOT_TRACKED).read_text() == GREEN_SNAPSHOT_ORIGINAL
            assert not (source / GREEN_SNAPSHOT_UNTRACKED).exists()
            wheel = root / "state" / distribution.DISTRIBUTION_WHEELS_DIRECTORY
            (wheel / f"llm_spendguard-{GREEN_SNAPSHOT_VERSION}-py3-none-any.whl").touch()
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch.object(distribution.config, "HOME", root / "state"), patch.object(
                distribution, "ensure_distribution_build_pip"), patch.object(
                distribution, "ensure_distribution_build_backend"), patch.object(
                distribution.subprocess, "run", side_effect=green_snapshot_build):
            distribution.ensure_distribution_wheel(target, checkout, GREEN_SNAPSHOT_POLICY)


if __name__ == "__main__":
    test_distribution_green_wheel_uses_committed_tree()
    print("PASS distribution green wheel snapshot")
