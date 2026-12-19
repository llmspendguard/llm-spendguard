"""Workspace provenance remains available after execution directories disappear."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-workspace-origin-")

import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.store.configuration import config_store
from spendguard.generate.execution import codex_exec
from spendguard.manage.token_operations import delegate_worktrees


def test_workspace_origin_attribution():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        origin = root / "real-project"
        origin.mkdir()
        workspace = root / "neutral-workspace"
        workspace.mkdir()
        with patch.object(config_store, "HOME", root / "state"):
            config_store.record_workspace_project_origin(workspace, origin)
            workspace.rmdir()
            assert config_store.project_of_cwd(workspace / "child", "codex") == origin.name
            unknown = root / "unknown-workspace"
            config_store.record_workspace_project_origin(unknown, None)
            assert config_store.project_of_cwd(unknown, "codex") == config_store.WORKSPACE_UNKNOWN_PROJECT


def test_codex_workspace_records_invoking_project():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        origin = root / "repo"
        origin.mkdir()
        workspace = root / "generated"
        workspace.mkdir()
        with patch.object(config_store, "HOME", root / "state"), \
             patch.object(codex_exec.tempfile, "mkdtemp", return_value=str(workspace)), \
             patch.object(codex_exec, "_run_prompt_in_cwd", return_value={}):
            codex_exec.run_prompt("test", cwd=str(origin))
            assert config_store.project_of_cwd(workspace, "codex") == origin.name


def test_delegate_workspace_records_invoking_project():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        origin = root / "repository"
        origin.mkdir()
        workspace = root / "workspace"
        def fake_git(_cwd, *arguments, **_kwargs):
            if arguments == ("rev-parse", "--show-toplevel"):
                return str(origin).encode()
            if arguments[:2] == ("worktree", "add"):
                workspace.mkdir()
                return b""
            if arguments == ("write-tree",):
                return b"baseline"
            return b""
        def make_workspace(**_kwargs):
            workspace.mkdir()
            return str(workspace)
        def check_origin(cwd):
            assert config_store.project_of_cwd(cwd, "codex") == origin.name
            return {}
        with patch.object(config_store, "HOME", root / "state"), \
             patch.object(delegate_worktrees, "_delegate_worktree_git", fake_git), \
             patch.object(delegate_worktrees.tempfile, "mkdtemp", side_effect=make_workspace):
            delegate_worktrees.run_isolated_delegate(check_origin, origin, worktree_root=root)


def test_unregistered_codex_workspace_uses_shared_bucket():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        with patch.object(tempfile, "tempdir", str(root)), \
             patch.object(config_store, "HOME", root / "state"):
            workspace = Path(tempfile.mkdtemp(prefix=codex_exec.CODEX_EXEC_WORK_DIRECTORY_PREFIX))
            workspace.rmdir()
            assert config_store.project_of_cwd(workspace / "child", "codex") == "spendguard-workspaces"
            ordinary = root / "projects" / workspace.name
            ordinary.mkdir(parents=True)
            assert config_store.project_of_cwd(ordinary, "codex") == workspace.name
            repo = Path(tempfile.mkdtemp(prefix=codex_exec.CODEX_EXEC_WORK_DIRECTORY_PREFIX))
            (repo / ".git").mkdir()
            assert config_store.project_of_cwd(repo, "codex") == repo.name
            malformed = root / (codex_exec.CODEX_EXEC_WORK_DIRECTORY_PREFIX + "repository")
            malformed.mkdir()
            assert config_store.project_of_cwd(malformed, "codex") == malformed.name


def test_existing_rows_are_only_counted():
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "fixture.sqlite"
        connection = sqlite3.connect(path)
        connection.execute("CREATE TABLE est_cells (project TEXT)")
        connection.executemany("INSERT INTO est_cells VALUES (?)", [("spendguard-codex-one",), ("spendguard-codex-two",), ("repo",)])
        connection.commit()
        connection.close()
        reader = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        count = reader.execute("SELECT count(*) FROM est_cells WHERE project GLOB ?", ("spendguard-codex-*",)).fetchone()[0]
        assert count == 2
        assert reader.execute("SELECT count(*) FROM est_cells").fetchone()[0] == 3
        reader.close()


if __name__ == "__main__":
    test_workspace_origin_attribution()
    test_codex_workspace_records_invoking_project()
    test_delegate_workspace_records_invoking_project()
    test_unregistered_codex_workspace_uses_shared_bucket()
    test_existing_rows_are_only_counted()
