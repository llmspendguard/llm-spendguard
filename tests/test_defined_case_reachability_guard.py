"""Exercise static direct-case reachability without executing fixture scripts."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-defined-case-reachability-guard-")
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "test"))
from defined_case_reachability_guard import defined_case_reachability_failures  # noqa: E402


def test_defined_case_reachability_detects_missing_and_collectors():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        fixture = root / "test_fixture.py"
        definitions = "def test_first():\n    pass\ndef test_second():\n    pass\n"
        fixture.write_text(definitions + "test_first()\n")
        assert defined_case_reachability_failures(root) == {fixture: ["test_second"]}
        fixture.write_text(definitions + "test_first()\ntest_second()\n")
        assert not defined_case_reachability_failures(root)
        fixture.write_text(definitions + "run_pytest_style(globals())\n")
        assert not defined_case_reachability_failures(root)
        fixture.write_text(definitions + "for name, fn in globals().items():\n"
                           "    if name.startswith('test_'):\n        print(fn)\n")
        assert defined_case_reachability_failures(root) == {fixture: ["test_first", "test_second"]}
        fixture.write_text(definitions + "for fn in unrelated:\n"
                           "    if unrelated_name.startswith('test_'):\n        globals()\n        fn()\n")
        assert defined_case_reachability_failures(root) == {fixture: ["test_first", "test_second"]}
        fixture.write_text(definitions + "for name, fn in globals().items():\n"
                           "    if other.startswith('test_'):\n        fn()\n")
        assert defined_case_reachability_failures(root) == {fixture: ["test_first", "test_second"]}
        fixture.write_text(definitions + "for name, fn in globals().items():\n"
                           "    if name.startswith('test_'):\n        fn()\n")
        assert not defined_case_reachability_failures(root)
        fixture.write_text(definitions + "if __name__ != '__main__':\n    test_first()\n")
        assert defined_case_reachability_failures(root) == {fixture: ["test_first", "test_second"]}
        fixture.write_text("class TestFixture:\n    pass\nprint(TestFixture)\n")
        assert defined_case_reachability_failures(root) == {fixture: ["TestFixture"]}
        fixture.write_text("def assert_fixture():\n    pass\n"
                           "def test_fixture():\n    assert_fixture()\n"
                           "run_pytest_style(globals())\n")
        assert not defined_case_reachability_failures(root)
        fixture.write_text("class TestFixture:\n    pass\nunittest.main()\n")
        assert not defined_case_reachability_failures(root)
        fixture.write_text("class TestFixture:\n    pass\nunittest.main(module='other')\n")
        assert defined_case_reachability_failures(root) == {fixture: ["TestFixture"]}
        fixture.write_text(definitions + "pytest.main([__file__])\n")
        assert not defined_case_reachability_failures(root)
        fixture.write_text(definitions + "pytest.main(['another_file'])\n")
        assert defined_case_reachability_failures(root) == {fixture: ["test_first", "test_second"]}
        fixture.write_text("def assert_fixture():\n    pass\n"
                           "def test_fixture():\n    runner(lambda: assert_fixture())\n"
                           "test_fixture()\n")
        assert not defined_case_reachability_failures(root)


if __name__ == "__main__":
    test_defined_case_reachability_detects_missing_and_collectors()
    print("[PASS] static case reachability and collectors")
