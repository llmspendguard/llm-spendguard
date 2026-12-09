"""Chunked and pytest runner children cannot inherit Git's repository-local hook environment."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

GIT_LOCAL_STRIP_REPO = Path(__file__).resolve().parents[1]
GIT_LOCAL_STRIP_GIT_COMMAND = ("git",)
GIT_LOCAL_STRIP_INIT_COMMAND = (*GIT_LOCAL_STRIP_GIT_COMMAND, "init", "-q")
GIT_LOCAL_STRIP_CONFIG_COMMAND = (*GIT_LOCAL_STRIP_GIT_COMMAND, "config", "user.name")
GIT_LOCAL_STRIP_REPOSITORY_DIRECTORY = ".git"
GIT_LOCAL_STRIP_CONFIG_FILENAME = "config"
GIT_LOCAL_STRIP_INDEX_FILENAME = "index"
GIT_LOCAL_STRIP_CHILD_DIRECTORY = "child"
GIT_LOCAL_STRIP_SENTINEL = "isolated-child-config"
GIT_LOCAL_STRIP_RUNNER_BUDGET_SCALE = 1
GIT_LOCAL_STRIP_PYTEST_RUNNER_BUDGET_SCALE = 1.0
GIT_LOCAL_STRIP_PYTEST_CHILD_FILENAME = "pytest_git_local_child.py"
GIT_LOCAL_STRIP_CHILD_CODE = """
import json
import os
import subprocess
import sys

git_command = json.loads(sys.argv[1])
names = subprocess.run(
    [*git_command, "rev-parse", "--local-env-vars"],
    capture_output=True, text=True, check=True,
).stdout.splitlines()
print(json.dumps(sorted(name for name in names if name in os.environ)))
subprocess.run([*git_command, "init", "-q"], check=True)
subprocess.run([*git_command, "config", "user.name", sys.argv[2]], check=True)
"""
GIT_LOCAL_STRIP_PYTEST_CHILD_CODE = f"""
import json
import os
import subprocess
import sys
import tempfile

git_command = {json.dumps(GIT_LOCAL_STRIP_GIT_COMMAND)}
names = subprocess.run(
    [*git_command, "rev-parse", "--local-env-vars"],
    capture_output=True, text=True, check=True,
).stdout.splitlines()
present_names = sorted(name for name in names if name in os.environ)
print(json.dumps(present_names), flush=True)
with tempfile.TemporaryDirectory() as child_directory:
    os.chdir(child_directory)
    subprocess.run([*git_command, "init", "-q"], check=True)
    subprocess.run([*git_command, "config", "user.name", {json.dumps(GIT_LOCAL_STRIP_SENTINEL)}], check=True)
sys.exit(bool(present_names))
"""
sys.path.insert(0, str(GIT_LOCAL_STRIP_REPO))
from scripts.test import chunked_suite  # noqa: E402

# test_runner reads this at import and, when set, writes a startup-coverage .pth into the running
# interpreter's site-packages; import it without that so this guard never mutates shared site-packages.
GIT_LOCAL_STRIP_RUNNER_COVERAGE_ENV = "SPENDGUARD_COVERAGE"
with patch.dict(os.environ):
    os.environ.pop(GIT_LOCAL_STRIP_RUNNER_COVERAGE_ENV, None)
    import test_runner  # noqa: E402


def verify_chunked_child_strips_git_repository_local_environment():
    with tempfile.TemporaryDirectory() as repository_root, tempfile.TemporaryDirectory() as scratch_root:
        repository = Path(repository_root)
        scratch = Path(scratch_root)
        subprocess.run(GIT_LOCAL_STRIP_INIT_COMMAND, cwd=repository, check=True)
        git_directory = repository / GIT_LOCAL_STRIP_REPOSITORY_DIRECTORY
        repository_config = git_directory / GIT_LOCAL_STRIP_CONFIG_FILENAME
        original_config_bytes = repository_config.read_bytes()
        child_directory = scratch / GIT_LOCAL_STRIP_CHILD_DIRECTORY
        child_directory.mkdir()
        hook_environment = {
            "GIT_DIR": str(git_directory),
            "GIT_WORK_TREE": str(repository),
            "GIT_INDEX_FILE": str(git_directory / GIT_LOCAL_STRIP_INDEX_FILENAME),
        }
        with patch.dict(os.environ, hook_environment):
            environment = chunked_suite._child_env(
                str(scratch), str(scratch), GIT_LOCAL_STRIP_RUNNER_BUDGET_SCALE
            )
        git_local_names = chunked_suite.GATE_GIT_REPOSITORY_LOCAL_ENV_NAMES
        assert "GIT_DIR" in git_local_names, git_local_names
        leaked_git_names = sorted(set(git_local_names).intersection(environment))
        assert not leaked_git_names, leaked_git_names  # names only: the env carries secrets
        child = subprocess.run(
            [sys.executable, "-c", GIT_LOCAL_STRIP_CHILD_CODE,
             json.dumps(GIT_LOCAL_STRIP_GIT_COMMAND), GIT_LOCAL_STRIP_SENTINEL],
            cwd=child_directory, env=environment, capture_output=True, text=True, check=True,
        )
        assert json.loads(child.stdout) == [], child.stdout
        assert repository_config.read_bytes() == original_config_bytes
        child_config = child_directory / GIT_LOCAL_STRIP_REPOSITORY_DIRECTORY / GIT_LOCAL_STRIP_CONFIG_FILENAME
        assert child_config.is_file()
        child_name = subprocess.run(
            GIT_LOCAL_STRIP_CONFIG_COMMAND, cwd=child_directory,
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        assert child_name == GIT_LOCAL_STRIP_SENTINEL, child_name


def verify_chunked_child_validation_refuses_git_repository_local_environment():
    with tempfile.TemporaryDirectory() as scratch_root:
        git_local_names = chunked_suite.GATE_GIT_REPOSITORY_LOCAL_ENV_NAMES
        clean_environment = {name: value for name, value in os.environ.items() if name not in git_local_names}
        with patch.dict(os.environ, clean_environment, clear=True):
            environment = chunked_suite._child_env(
                scratch_root, scratch_root, GIT_LOCAL_STRIP_RUNNER_BUDGET_SCALE
            )
        environment["GIT_DIR"] = scratch_root
        try:
            chunked_suite.validate_gate_child_environment(environment, scratch_root, scratch_root)
        except chunked_suite.GateTestEnvironmentError as exc:
            assert "git repository-local variable(s) leaked" in str(exc), exc
            assert "GIT_DIR" in str(exc), exc
        else:
            raise AssertionError("validation accepted a leaked GIT_DIR")


def verify_pytest_runner_child_strips_git_repository_local_environment():
    assert (test_runner.MIN_RUNNER_SCALE <= GIT_LOCAL_STRIP_PYTEST_RUNNER_BUDGET_SCALE
            <= test_runner.MAX_RUNNER_SCALE)
    with tempfile.TemporaryDirectory() as repository_root, tempfile.TemporaryDirectory() as child_root:
        repository = Path(repository_root)
        subprocess.run(GIT_LOCAL_STRIP_INIT_COMMAND, cwd=repository, check=True)
        git_directory = repository / GIT_LOCAL_STRIP_REPOSITORY_DIRECTORY
        repository_config = git_directory / GIT_LOCAL_STRIP_CONFIG_FILENAME
        original_config_bytes = repository_config.read_bytes()
        child_script = Path(child_root) / GIT_LOCAL_STRIP_PYTEST_CHILD_FILENAME
        child_script.write_text(GIT_LOCAL_STRIP_PYTEST_CHILD_CODE)
        hook_environment = {
            "GIT_DIR": str(git_directory),
            "GIT_WORK_TREE": str(repository),
            "GIT_INDEX_FILE": str(git_directory / GIT_LOCAL_STRIP_INDEX_FILENAME),
        }
        with patch.dict(os.environ, hook_environment):
            test_runner.test_script(str(child_script), GIT_LOCAL_STRIP_PYTEST_RUNNER_BUDGET_SCALE)
        assert repository_config.read_bytes() == original_config_bytes


if __name__ == "__main__":
    verify_chunked_child_strips_git_repository_local_environment()
    print("[OK] chunked child stripped Git repository-local variables and preserved host config")
    verify_chunked_child_validation_refuses_git_repository_local_environment()
    print("[OK] chunked child validation refused a leaked GIT_DIR")
    verify_pytest_runner_child_strips_git_repository_local_environment()
    print("[OK] pytest runner child stripped Git repository-local variables and preserved host config")
