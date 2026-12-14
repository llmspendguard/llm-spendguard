"""Detect test cases hidden from the chunked suite's file collector."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-chunked-collection-case-coverage-")
import ast
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
TEST_DIRECTORY = REPOSITORY_ROOT / "tests"
COLLECTOR_PATH = REPOSITORY_ROOT / "scripts" / "test" / "chunked_suite.py"
COLLECTOR_SPEC = importlib.util.spec_from_file_location("chunked_suite_collection_guard", COLLECTOR_PATH)
COLLECTOR_MODULE = importlib.util.module_from_spec(COLLECTOR_SPEC)
COLLECTOR_SPEC.loader.exec_module(COLLECTOR_MODULE)


def uncollected_case_files(test_directory):
    """Return Python files with top-level test definitions omitted by the collector."""
    with patch.object(COLLECTOR_MODULE, "TESTS", str(test_directory)):
        collected = {Path(path).resolve() for path in COLLECTOR_MODULE._test_files()}
    missing = []
    for path in sorted(test_directory.glob("*.py")):
        if path.name == "test_runner.py":
            continue  # pytest entry point, not a child script
        tree = ast.parse(path.read_bytes(), filename=str(path))
        has_cases = any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")
            or isinstance(node, ast.ClassDef) and node.name.startswith("Test")
            for node in tree.body
        )
        if has_cases and path.resolve() not in collected:
            missing.append(path)
    return missing


def test_chunked_collector_covers_case_definitions():
    missing = uncollected_case_files(TEST_DIRECTORY)
    assert not missing, f"test cases omitted by chunked collector: {missing}"


def test_chunked_collector_detects_misnamed_case():
    with TemporaryDirectory() as directory:
        fixture = Path(directory) / "foo_test.py"
        fixture.write_text("def test_x():\n    pass\n")
        assert uncollected_case_files(Path(directory)) == [fixture]


if __name__ == "__main__":
    for case in (test_chunked_collector_detects_misnamed_case, test_chunked_collector_covers_case_definitions):
        case()
        print(f"PASS {case.__name__}")
