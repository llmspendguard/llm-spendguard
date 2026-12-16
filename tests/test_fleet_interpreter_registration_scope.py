"""Registration excludes transient interpreters using structural path facts."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-registration-scope-")

import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.platform import fleet


def test_registration_scope_temp_and_linked_worktree():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        temporary = root / "temp"
        scratch = root / "scratchpad"
        checkout = root / "checkout"
        linked = root / "linked"
        for path in (temporary, scratch, checkout, linked):
            path.mkdir()
        (checkout / ".git").mkdir()
        (linked / ".git").write_text(f"gitdir: {checkout / '.git' / 'worktrees' / 'linked'}\n")
        classify = lambda path: fleet.interpreter_registration_refusal(
            path, temporary_roots=(temporary,), scratchpad_root=scratch)
        assert classify(temporary / "venv" / "bin" / "python") == "temporary_root"
        assert classify(scratch / "venv" / "bin" / "python") == "scratchpad"
        assert classify(linked / "venv" / "bin" / "python") == "linked_worktree"
        assert classify(checkout / "venv" / "bin" / "python") is None


def test_registration_scope_refuses_before_registry_write():
    with patch.object(fleet, "interpreter_registration_refusal", return_value="temporary_root", create=True), \
            patch.object(fleet, "_fleet_db", side_effect=AssertionError("registry opened")) as registry:
        assert fleet.register_enforcing_interpreter() is False
        registry.assert_not_called()


if __name__ == "__main__":
    test_registration_scope_temp_and_linked_worktree()
    test_registration_scope_refuses_before_registry_write()
