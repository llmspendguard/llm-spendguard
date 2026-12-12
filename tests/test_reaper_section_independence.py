"""Failures in one inventory section cannot suppress the other."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-reaper-section-independence-")
from spendguard.manage.token_operations.mcp_orphan_inventory import scan_configured_mcp_orphans
from unittest.mock import patch


def test_reaper_sections_use_independent_snapshots():
    calls = []
    sections = []

    def section_snapshot():
        calls.append(True)
        if len(calls) == 1:
            raise PermissionError("fixture snapshot denied")
        return {}

    scan_configured_mcp_orphans(snapshot_reader=section_snapshot, protected_reader=set,
                                peer_probe=lambda *_: (None, "fixture"), sections=sections)
    assert [entry["name"] for entry in sections] == ["configured_mcp", "lane_orphans"]
    assert [entry["status"] for entry in sections] == ["unavailable", "ok"]
    assert "fixture snapshot denied" in sections[0]["error"]


def test_reaper_missing_process_tool_is_undetermined():
    with patch("spendguard.manage.token_operations.mcp_orphan_inventory.subprocess.run",
               side_effect=FileNotFoundError("process tool missing")):
        candidates = scan_configured_mcp_orphans(execute=True, protected_reader=set)
    assert candidates and all(candidate["verdict"] == "UNDETERMINED" for candidate in candidates)
    assert all("process tool missing" in candidate["evidence"] and not candidate["killed"]
               for candidate in candidates)


if __name__ == "__main__":
    test_reaper_sections_use_independent_snapshots()
    test_reaper_missing_process_tool_is_undetermined()
    print("OK test_reaper_section_independence")
