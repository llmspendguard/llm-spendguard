"""Keep operating-system process-group calls inside their platform boundary."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-process-group-boundary-guard-")
import ast
from pathlib import Path

GROUP_BOUNDARY_SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src"
GROUP_BOUNDARY_MODULE = GROUP_BOUNDARY_SOURCE_ROOT / "spendguard/manage/token_operations/process_group_reaper.py"


def assert_process_group_calls_are_centralized():
    violations = []
    for source in GROUP_BOUNDARY_SOURCE_ROOT.rglob("*.py"):
        if source == GROUP_BOUNDARY_MODULE:
            continue
        for node in ast.walk(ast.parse(source.read_text(), filename=str(source))):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if not isinstance(node.func.value, ast.Name) or node.func.value.id != "os":
                continue
            if node.func.attr in {"killpg", "getpgid"} or (
                    node.func.attr == "kill" and node.args and isinstance(node.args[0], ast.UnaryOp)
                    and isinstance(node.args[0].op, ast.USub)):
                violations.append(f"{source}:{node.lineno}")
    assert not violations, violations


if __name__ == "__main__":
    assert_process_group_calls_are_centralized()
    print("process group boundary guard: passed")
