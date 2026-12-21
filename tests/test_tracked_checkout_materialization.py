"""Tracked checkout copies include edits and omit untracked files."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-tracked-checkout-")
from pathlib import Path
import subprocess
import tempfile

from _tracked_checkout_materialization import materialize_tracked_checkout


def test_tracked_checkout_includes_edits_and_omits_untracked():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "source"
        root.mkdir()
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        tracked = root / "tracked.txt"
        tracked.write_text("original")
        deleted = root / "deleted.txt"
        deleted.write_text("deleted")
        link = root / "tracked-link"
        link.symlink_to(tracked.name)
        subprocess.run(["git", "-C", str(root), "add", tracked.name, deleted.name, link.name], check=True)
        tracked.write_text("edited")
        deleted.unlink()
        (root / "untracked.txt").write_text("excluded")
        (root / ".gitignore").write_text("ignored/\n")
        (root / "ignored").mkdir()
        (root / "ignored" / "data").write_text("excluded")
        destination = Path(directory) / "copy"
        materialize_tracked_checkout(root, destination)
        assert (destination / tracked.name).read_text() == "edited"
        assert (destination / link.name).is_symlink()
        assert (destination / link.name).read_text() == "edited"
        assert not (destination / deleted.name).exists()
        assert not (destination / "ignored").exists()
        assert not (destination / "untracked.txt").exists()
        assert not (destination / ".git").exists()


if __name__ == "__main__":
    test_tracked_checkout_includes_edits_and_omits_untracked()
