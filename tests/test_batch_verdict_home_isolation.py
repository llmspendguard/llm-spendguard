"""Batch verdict scripts must isolate their homes even with inherited markers."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-batch-verdict-home-isolation-')
import ast
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

SCRIPT_NAMES = (
    "test_batch_verdict_fast_readers.py",
    "test_batch_verdict_surface_agreement.py",
    "test_batch_verdict_persistence.py",
)


def test_batch_verdict_scripts_replace_inherited_home():
    class ReexecRequested(Exception):
        pass

    for name in SCRIPT_NAMES:
        path = Path(__file__).with_name(name)
        tree = ast.parse(path.read_text(), filename=str(path))
        prefix = []
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("spendguard"):
                break
            prefix.append(node)
        with tempfile.TemporaryDirectory() as inherited_home:
            environment = {"SPENDGUARD_TEST_ISOLATED": "1"}
            with patch.dict(os.environ, environment, clear=False), patch.object(os, "execv", side_effect=ReexecRequested):
                os.environ.pop("SPENDGUARD_HOME", None)
                try:
                    exec(compile(ast.Module(body=prefix, type_ignores=[]), str(path), "exec"), {"__file__": str(path)})
                except ReexecRequested:
                    pass
                assert os.environ.get("SPENDGUARD_HOME") not in (None, inherited_home), name
                assert Path(os.environ["SPENDGUARD_HOME"]).is_dir(), name


if __name__ == "__main__":
    test_batch_verdict_scripts_replace_inherited_home()
    print("batch verdict inherited home isolation: PASS")
