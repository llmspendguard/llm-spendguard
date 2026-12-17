"""Transient interpreter classification and registration remain independent."""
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


def test_registration_scope_allows_transient_interpreter():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        executable = root / "bin" / "python"
        executable.parent.mkdir()
        executable.touch()
        assert fleet.interpreter_registration_refusal(executable) == "temporary_root"
        with patch.object(fleet.sys, "executable", str(executable)), patch.object(fleet.sys, "prefix", str(root)):
            assert fleet.register_enforcing_interpreter(), fleet._registration_failure
            assert str(executable) in {row["python_executable"] for row in fleet.registered_interpreters()}


if __name__ == "__main__":
    test_registration_scope_temp_and_linked_worktree()
    test_registration_scope_allows_transient_interpreter()
