"""Failures in one inventory section cannot suppress the other."""
from spendguard.manage.token_operations.mcp_orphan_inventory import scan_configured_mcp_orphans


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


if __name__ == "__main__":
    test_reaper_sections_use_independent_snapshots()
    print("OK test_reaper_section_independence")
