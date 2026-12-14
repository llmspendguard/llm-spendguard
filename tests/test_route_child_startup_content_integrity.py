"""The route child safety control must detect changes to startup-created files."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-route-child-startup-content-integrity-")
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from _pytest_fixture_bridge import snapshot_route_child_home, verify_route_child_rejects_unowned_home


def test_route_child_startup_content_integrity():
    def simulate_child_startup(args, *, env, capture_output):
        home = Path(env["SPENDGUARD_HOME"])
        is_control = args[1:3] == ["-c", "pass"]
        startup_file = home / "startup-file"
        startup_file.write_bytes(b"original")
        before = snapshot_route_child_home(home)
        if not is_control:
            startup_file.write_bytes(b"modified")
            Path(args[5]).write_text(json.dumps([before, snapshot_route_child_home(home)]))
        return SimpleNamespace(returncode=0 if is_control else 1, stderr=b"")

    with patch("subprocess.run", side_effect=simulate_child_startup):
        try:
            verify_route_child_rejects_unowned_home(__file__, [], {})
        except AssertionError:
            return
    raise AssertionError("modified startup-created file was not detected")


if __name__ == "__main__":
    test_route_child_startup_content_integrity()
    print("[OK] startup file mutation rejected")
