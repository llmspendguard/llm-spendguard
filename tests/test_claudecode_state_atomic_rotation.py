"""The high-volume Claude Code state retains one previous generation without copying it."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-claudecode-rotation-")

import json
from pathlib import Path
from unittest.mock import patch

from spendguard import config
from spendguard.generate.spend_capture import claudecode


def test_claudecode_rotation_preserves_inode_and_avoids_copies():
    path = config.state_path("claudecode")
    assert claudecode._save_claudecode_state({"sequence": 1})
    original_inode = path.stat().st_ino
    with patch.object(Path, "read_bytes", side_effect=AssertionError("old bytes copied")), patch.object(
        Path, "write_bytes", side_effect=AssertionError("old bytes copied")
    ):
        assert claudecode._save_claudecode_state({"sequence": 2})
    previous = Path(str(path) + "~")
    assert previous.stat().st_ino == original_inode
    assert json.loads(previous.read_text()) == {"sequence": 1}
    assert json.loads(path.read_text()) == {"sequence": 2}
    assert not list(path.parent.glob(f"{path.stem}.2*{path.suffix}"))


def test_claudecode_staging_failure_leaves_previous_content_readable():
    path = config.state_path("claudecode")
    assert claudecode._save_claudecode_state({"sequence": 2})
    original = path.read_bytes()
    with patch("os.fsync", side_effect=OSError("injected staging failure")):
        assert not claudecode._save_claudecode_state({"sequence": 3})
    assert path.read_bytes() == original
    assert json.loads(path.read_text()) == {"sequence": 2}


if __name__ == "__main__":
    import sys

    checks = (test_claudecode_rotation_preserves_inode_and_avoids_copies,
              test_claudecode_staging_failure_leaves_previous_content_readable)
    for check in checks:
        if len(sys.argv) == 1 or check.__name__ in sys.argv[1:]:
            check()
    print("OK test_claudecode_state_atomic_rotation")
