"""Receipt groups durable lane failures by their recorded class and names its window."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-refusal-class-")


def test_lane_refusal_class_window():
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import patch
    from spendguard.store.spend_search import ledger_read
    from spendguard.store.reference_data import reference_data_accessors
    from spendguard.store.spend_search import ledger_read_accessors
    from spendguard import lane_registry

    from spendguard.store.spend_search.call_time_disclosure import attach_call_time_disclosure, build_call_time_disclosure

    def read_rows(request, *_args):
        if "disposition_reason" in request.sql:
            return attach_call_time_disclosure(
                (SimpleNamespace(values=("rate_limited", "test-lane", "test-model", 2)),
                 SimpleNamespace(values=("deadline_expired", "test-lane", "test-model", 1))),
                build_call_time_disclosure(None, (("cutoff", ">=",
                    ledger_read.bind_ledger_time_bound(_args[1][0][2])),)))
        return []

    with patch.object(lane_registry, "all_lanes", return_value=[]), \
         patch.object(reference_data_accessors, "resolve_lane_unserved_ids", return_value=[]), \
         patch.object(Path, "exists", return_value=True), \
         patch.object(ledger_read_accessors, "resolve_ledger_read_table_exists", return_value=True), \
         patch.object(ledger_read, "_read_call_sql_with_disclosure", side_effect=read_rows), \
         patch.object(ledger_read_accessors, "resolve_read_ledger_sql", return_value=[]):
        lines = ledger_read.lane_failure_visibility_lines()
    assert lines.call_time_disclosure.bounds[0].parameter == "cutoff"
    assert any("24 h" in line for line in lines)
    assert any("rate_limited" in line and "2" in line for line in lines)
    assert any("deadline_expired" in line and "1" in line for line in lines)


if __name__ == "__main__":
    test_lane_refusal_class_window()
    print("PASS lane refusal class window")
