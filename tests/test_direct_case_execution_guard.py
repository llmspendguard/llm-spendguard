"""Mutation proof for the direct-script case-execution guard."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-direct-case-execution-guard-")
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "test"))
from direct_case_execution_guard import inspect_direct_case_execution  # noqa: E402


def test_direct_case_execution_guard_rejects_uninvoked_case():
    with tempfile.TemporaryDirectory() as directory:
        script = Path(directory) / "fixture.py"
        script.write_text("def test_uninvoked_fixture():\n    pass\n")
        ok, detail = inspect_direct_case_execution(script)
        assert not ok and "test_uninvoked_fixture" in detail, detail
        script.write_text("def test_invoked_fixture():\n    pass\ntest_invoked_fixture()\n")
        ok, detail = inspect_direct_case_execution(script)
        assert ok, detail
        script.write_text("def test_called_fixture():\n    pass\n"
                          "def test_missing_fixture():\n    pass\n"
                          "test_called_fixture()\n")
        ok, detail = inspect_direct_case_execution(script)
        assert not ok and "test_missing_fixture" in detail, detail
        script.write_text("class TestReceiptFixture:\n"
                          "    def test_called_method(self):\n        pass\n"
                          "    def test_missing_method(self):\n        pass\n"
                          "TestReceiptFixture().test_called_method()\n")
        ok, detail = inspect_direct_case_execution(script)
        assert not ok and "TestReceiptFixture.test_missing_method" in detail, detail
        script.write_text("import os\nos._exit(0)\n")
        ok, detail = inspect_direct_case_execution(script)
        assert not ok and "indeterminate" in detail, detail


if __name__ == "__main__":
    test_direct_case_execution_guard_rejects_uninvoked_case()
    print("[PASS] direct case guard rejects silent cases and missing receipts")
