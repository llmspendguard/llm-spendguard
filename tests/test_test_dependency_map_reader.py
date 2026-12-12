"""Contract for reading dependency evidence without choosing a test policy."""
import sys
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPOSITORY_ROOT))

from scripts.test.test_dependency_map_reader import (  # noqa: E402
    dependency_evidence_for_test,
    intersecting_dependency_evidence,
)

TEST_FIRST = "tests/first.py"
TEST_SECOND = "tests/second.py"
TEST_MISSING = "tests/missing.py"
SOURCE_FIRST = "src/first.py"
SOURCE_SHARED = "src/shared.py"
SOURCE_UNKNOWN = "src/unknown.py"


def check_dependency_map_reader_contract():
    evidence = {"tests": {
        TEST_FIRST: {"paths": [SOURCE_FIRST, SOURCE_SHARED], "complete": True, "reasons": []},
        TEST_SECOND: {"paths": [SOURCE_SHARED], "complete": False, "reasons": ["child did not exit"]},
    }}
    assert dependency_evidence_for_test(evidence, TEST_FIRST) == ({SOURCE_FIRST, SOURCE_SHARED}, True)
    assert dependency_evidence_for_test(evidence, TEST_MISSING) == (set(), False)
    assert intersecting_dependency_evidence(evidence, {SOURCE_FIRST, SOURCE_UNKNOWN}) == (
        {TEST_FIRST}, {TEST_SECOND}, {SOURCE_UNKNOWN})


if __name__ == "__main__":
    check_dependency_map_reader_contract()
    print("dependency map reader contract: PASS")
