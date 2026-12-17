"""Distribution reports classification counts and names the blocking targets."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-classification-report-")
from spendguard.platform import distribution
from unittest.mock import patch


def test_distribution_classification_and_refusals():
    rows = [{"surface": "one", "kind": "venv"}, {"surface": "two", "kind": "venv"},
            {"surface": "three", "kind": "venv"}]
    planned = [("one", {"kind": "venv"}, {}, True, None),
               ("two", {"kind": "venv"}, {}, "hook_free_declared", None),
               ("three", {"kind": "venv", "selection_class": "active_service_venv"}, {}, False, None)]
    counts = distribution.annotate_distribution_target_classes(rows, planned)
    assert rows[0]["classification"] == "development_venv"
    assert rows[1]["classification"] == "hook_free_declared"
    assert rows[2]["classification"] == "active_service_venv"
    assert counts == {"development_venv": 1, "hook_free_declared": 1, "active_service_venv": 1}
    reason = distribution.describe_distribution_arm_blockers(
        {"failures": [{"surface": "target-a", "error": "denied"}]},
        {"target-b": ("held", "shared target")}, [("target-c", None, "unknown")])
    assert all(value in reason for value in ("target-a", "denied", "target-b", "shared target", "target-c", "unknown"))


def test_distribution_enumeration_refusal_reports_its_class():
    with patch.object(distribution, "distribution_host_pip_capability", return_value=(None, "unavailable")):
        result = distribution.distribute_fleet(check=True)
    assert result["surfaces"][0]["classification"] == "enumeration"
    assert result["summary"]["classification_counts"] == {"enumeration": 1}


if __name__ == "__main__":
    test_distribution_classification_and_refusals()
    test_distribution_enumeration_refusal_reports_its_class()
