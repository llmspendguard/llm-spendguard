"""Reject direct packaging subprocesses that name a repository checkout as source or cwd."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-packaging-build-source-guard-")
import ast
from pathlib import Path

PACKAGING_GUARD_TESTS = Path(__file__).resolve().parent
PACKAGING_ROOT_NAMES = frozenset({"REPOSITORY_ROOT", "PROJECT_ROOT", "REPO_ROOT"})


def find_direct_checkout_build_calls(source):
    """Find direct subprocess calls containing a fixed build command and checkout root."""
    violations = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if not isinstance(node.func.value, ast.Name) or node.func.value.id != "subprocess":
            continue
        values = {item.value for item in ast.walk(node) if isinstance(item, ast.Constant) and isinstance(item.value, str)}
        names = {item.id for item in ast.walk(node) if isinstance(item, ast.Name)}
        packaging = ("pip" in values and bool({"wheel", "install"} & values)
                     or "setup.py" in values and "build" in values
                     or "DISTRIBUTION_WHEEL_BUILD_COMMAND" in names)
        if packaging and PACKAGING_ROOT_NAMES & names:
            violations.append(node.lineno)
    return violations


def test_direct_packaging_builds_avoid_checkout():
    violations = {str(path.relative_to(PACKAGING_GUARD_TESTS)): lines
                  for path in PACKAGING_GUARD_TESTS.rglob("*.py")
                  if (lines := find_direct_checkout_build_calls(path.read_text(encoding="utf-8")))}
    assert not violations, violations


if __name__ == "__main__":
    test_direct_packaging_builds_avoid_checkout()
