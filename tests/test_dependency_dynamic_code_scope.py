"""The map names dynamic-code limits and reports source-scan failures."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-dependency-dynamic-code-scope-')
import sys
import tempfile
from pathlib import Path

DEPENDENCY_SCOPE_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(DEPENDENCY_SCOPE_ROOT / "scripts" / "test"))

from chunked_suite import dependency_dynamic_code_scope  # noqa: E402


def check_dependency_dynamic_code_scope():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "sample.py").write_text("exec('pass')\neval('1')\n")
        count, failures = dependency_dynamic_code_scope(root)
        assert count == 2 and not failures
        (root / "broken.py").write_text("def broken(")
        count, failures = dependency_dynamic_code_scope(root)
        assert count == 2 and len(failures) == 1 and "broken.py" in failures[0]


if __name__ == "__main__":
    check_dependency_dynamic_code_scope()
    print("dependency dynamic code scope: PASS")
