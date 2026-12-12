"""Ruff verification gates must not depend on persistent repository caches."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-ruff-gate-cache-isolation-")
import ast
from pathlib import Path


RUFF_GATE_CHECKOUT = Path(__file__).resolve().parents[1]

RUFF_GATE_SCRIPTS = (
    RUFF_GATE_CHECKOUT / "scripts/test/chunked_suite.py",
    RUFF_GATE_CHECKOUT / "scripts/test/readiness_environment_evidence.py",
)


def verify_ruff_gate_commands_disable_cache():
    for script in RUFF_GATE_SCRIPTS:
        tree = ast.parse(script.read_text())
        commands = [
            [element.value for element in node.elts if isinstance(element, ast.Constant)]
            for node in ast.walk(tree) if isinstance(node, ast.List)
        ]
        ruff_commands = [command for command in commands if "ruff" in command and "check" in command]
        assert ruff_commands, f"No Ruff check found in {script}"
        assert all("--no-cache" in command for command in ruff_commands), script


if __name__ == "__main__":
    verify_ruff_gate_commands_disable_cache()
    print("Ruff gates disable persistent caches: PASS")
