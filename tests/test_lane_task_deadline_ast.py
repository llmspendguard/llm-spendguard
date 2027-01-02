"""Prevent task execution from deriving fresh deadlines from a clock call."""

import ast
from pathlib import Path

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-deadline-ast-")

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "src" / "spendguard"
EXECUTION_PATHS = (
    SOURCE / "manage" / "routing" / "lane_balance.py",
    SOURCE / "manage" / "routing" / "lane_fan_coordination.py",
    *sorted((SOURCE / "manage" / "token_operations").glob("*daemon*.py")),
    *sorted((SOURCE / "generate" / "execution").glob("*exec.py")),
    SOURCE / "generate" / "execution" / "execution_accessors.py",
)
# Cache expiry, process maintenance, rate-limit probes, and hedge launch scheduling
# are lifecycle/scheduling clocks, rather than provider task execution budgets.
LIFECYCLE_CLOCKS = {
    "_connect_broker_with_missing_cache",
    "broker_ensure_running",
    "read_pool_rate_limits",
    "_terminate",
    # Pool teardown starts only after admitted calls drain; this bounds process
    # maintenance, independently of every caller's TaskDeadlines.
    "pool_shutdown",
    # Broker teardown likewise begins after answers drain and bounds only the
    # owner process's transport and worker cleanup, never a caller's task.
    "broker_shutdown",
}


def test_task_execution_never_builds_a_deadline_from_clock_plus_budget():
    failures = []
    for path in EXECUTION_PATHS:
        tree = ast.parse(path.read_text(), filename=str(path))
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        for node in ast.walk(tree):
            if not isinstance(node, ast.BinOp) or not isinstance(node.op, ast.Add):
                continue
            parent = node
            while parent in parents and not isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                parent = parents[parent]
            aliases = {target.id for assignment in ast.walk(parent)
                       if isinstance(assignment, ast.Assign) and isinstance(assignment.value, ast.Call)
                       and isinstance(assignment.value.func, ast.Attribute)
                       and assignment.value.func.attr in {"monotonic", "time"}
                       for target in assignment.targets if isinstance(target, ast.Name)}
            clock_call = any(
                isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute)
                and item.func.attr in {"monotonic", "time"}
                for item in ast.walk(node)
            )
            clock_alias = any(isinstance(item, ast.Name) and item.id in aliases
                              for item in (node.left, node.right))
            if not clock_call and not clock_alias:
                continue
            name = getattr(parent, "name", "<module>")
            if (path.name == "lane_balance.py" and name == "submit_settlement"
                    and ast.unparse(node) == "time.monotonic() + max(0.0, deadline_s)"):
                continue  # Callback pool lifecycle deadline, independent of provider task execution.
            if name == "run_hedged_lane_attempt" and ast.unparse(node) == "clock.monotonic() + window":
                continue  # Hedge launch scheduling; not a provider execution deadline.
            if name in LIFECYCLE_CLOCKS or (path.name == "lane_fan_coordination.py" and name in {
                "__init__", "record_fan_admission"
            }):
                continue
            failures.append(f"{path.relative_to(ROOT)}:{node.lineno}: {ast.unparse(node)}")
    assert not failures, "task deadlines must come from TaskDeadlines: " + "; ".join(failures)


if __name__ == "__main__":
    test_task_execution_never_builds_a_deadline_from_clock_plus_budget()
