"""Lane failures stay visible on operator reporting surfaces."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-refusal-visibility-")
from unittest.mock import patch


def test_lane_visibility_lines():
    from spendguard.store.spend_search.ledger_read import lane_failure_visibility_lines
    from spendguard import lane_registry
    from spendguard.store.reference_data import reference_data_accessors
    from pathlib import Path
    from types import SimpleNamespace
    recent = SimpleNamespace(values=("model-for-test", "offline; fix: login-command", 1))
    with patch.object(lane_registry, "all_lanes", return_value=["lane-for-test"]), \
         patch.object(reference_data_accessors, "resolve_lane_unserved_ids", return_value=["model-for-test"]), \
         patch.object(Path, "exists", return_value=True), \
         patch("spendguard.store.spend_search.ledger_read_accessors.resolve_ledger_read_table_exists", side_effect=lambda table: table == "decisions"), \
         patch("spendguard.store.spend_search.ledger_read_accessors.resolve_read_ledger_sql", return_value=[recent]), \
         patch("spendguard.capability_cli_parsing.registered_cli_option_token", return_value="--reprobe"):
        lines = lane_failure_visibility_lines()
    assert any("🔴" in line and "lane-for-test" in line and "model-for-test" in line and "--reprobe" in line for line in lines)
    assert any("🔴" in line and "offline" in line and "login-command" in line for line in lines)


if __name__ == "__main__":
    test_lane_visibility_lines()
    print("PASS lane refusal visibility")
