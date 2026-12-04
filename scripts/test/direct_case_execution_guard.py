"""Check whether direct script execution entered every defined test case.

Run this guard with test paths as arguments. A missing execution receipt, including
when a script replaces its process, is reported as an indeterminate failure.
"""
import ast
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile

DIRECT_CASE_CHILD_FLAG = "--direct-case-child"
DIRECT_CASE_PREFIX = "test_"


def direct_case_defined_names(script_path):
    tree = ast.parse(Path(script_path).read_text(), filename=str(script_path))
    names = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(DIRECT_CASE_PREFIX):
            names.add(node.name)
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            names.update(f"{node.name}.{method.name}" for method in node.body
                         if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
                         and method.name.startswith(DIRECT_CASE_PREFIX))
    return names


def direct_case_profile_child(script_path, receipt_path):
    expected = direct_case_defined_names(script_path)
    seen = set()
    resolved = os.path.realpath(script_path)

    def track_direct_case_calls(frame, event, argument):
        if (event == "call" and frame.f_code.co_qualname in expected
                and os.path.realpath(frame.f_code.co_filename) == resolved):
            seen.add(frame.f_code.co_qualname)

    sys.argv = [script_path]
    sys.path[0] = str(Path(script_path).resolve().parent)
    sys.setprofile(track_direct_case_calls)
    try:
        runpy.run_path(script_path, run_name="__main__")
    finally:
        sys.setprofile(None)
        Path(receipt_path).write_text(json.dumps(sorted(seen)))


def inspect_direct_case_execution(script_path):
    expected = direct_case_defined_names(script_path)
    with tempfile.TemporaryDirectory() as directory:
        receipt = Path(directory) / "receipt.json"
        child = subprocess.run([sys.executable, __file__, DIRECT_CASE_CHILD_FLAG,
                                str(script_path), str(receipt)], capture_output=True, text=True)
        if child.returncode:
            return False, f"script exited {child.returncode}: {child.stderr or child.stdout}"
        if not receipt.exists():
            return False, "case execution indeterminate: child did not write a receipt (possibly re-exec)"
        seen = set(json.loads(receipt.read_text()))
        missing = expected - seen
        if missing:
            return False, f"unexecuted cases: {', '.join(sorted(missing))}"
        return True, f"{len(seen.intersection(expected))}/{len(expected)} defined cases executed"


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == DIRECT_CASE_CHILD_FLAG:
        direct_case_profile_child(sys.argv[2], sys.argv[3])
    else:
        if len(sys.argv) < 2:
            raise SystemExit("supply one or more test script paths")
        direct_case_failed = False
        for direct_case_path in sys.argv[1:]:
            direct_case_ok, direct_case_message = inspect_direct_case_execution(direct_case_path)
            print(f"[{'PASS' if direct_case_ok else 'FAIL'}] {direct_case_path}: {direct_case_message}")
            direct_case_failed |= not direct_case_ok
        raise SystemExit(int(direct_case_failed))
