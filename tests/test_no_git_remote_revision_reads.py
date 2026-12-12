"""Tests must not depend on mutable remote-tracking refs or checkout history."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-no-git-remote-revision-reads-")
import ast
import sys
from pathlib import Path

TEST_DIRECTORY = Path(__file__).resolve().parent
TEST_PATTERN = "*.py"
REMOTE_PREFIX = "origin/"
GIT_COMMAND = "git"
SUBPROCESS_CALLS = frozenset({"run", "Popen", "check_call", "check_output", "call"})
REVIEWED_REVISION_READS = frozenset()


def find_remote_revision_subprocesses(source):
    """Find literal remote refs in direct subprocess argument lists starting with git."""
    violations = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess"
                and node.func.attr in SUBPROCESS_CALLS):
            continue
        argv = node.args[0] if node.args else next(
            (keyword.value for keyword in node.keywords if keyword.arg == "args"), None)
        if not (isinstance(argv, (ast.List, ast.Tuple)) and argv.elts
                and isinstance(argv.elts[0], ast.Constant) and argv.elts[0].value == GIT_COMMAND):
            continue
        if any(isinstance(item, ast.Constant) and isinstance(item.value, str)
               and REMOTE_PREFIX in item.value for arg in argv.elts[1:] for item in ast.walk(arg)):
            violations.append(node.lineno)
    return violations


def check_remote_revision_test_directory(directory):
    """Check every Python file in a test directory, including reviewed exceptions."""
    violations = [(path.name, find_remote_revision_subprocesses(path.read_text()))
                  for path in sorted(directory.glob(TEST_PATTERN))]
    return [(name, lines) for name, lines in violations if lines and name not in REVIEWED_REVISION_READS]


if __name__ == "__main__":
    directory = Path(sys.argv[1]) if len(sys.argv) > 1 else TEST_DIRECTORY
    failures = check_remote_revision_test_directory(directory)
    if failures:
        print(f"FAIL remote-tracking git revision reads: {failures}")
        raise SystemExit(1)
    print("PASS no tests read remote-tracking git revisions")
