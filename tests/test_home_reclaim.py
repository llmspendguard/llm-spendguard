"""Home artifact reclamation selectors, fail-closed guards, mutation boundary, and surfaces."""
from __future__ import annotations

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-home-reclaim-")

from datetime import datetime, timedelta, timezone
import os
import json
from pathlib import Path
import sys
import tempfile

os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from _script_checks import record_script_check
from spendguard.platform import home_reclaim_allocation_ownership
from spendguard.platform import home_reclaim
from spendguard.manage.token_operations.delegate_execution_record_store import (
    delegate_record_archive_path, read_delegate_record_bytes,
)

NOW = datetime(2026, 11, 17, tzinfo=timezone.utc)
OLD = NOW - timedelta(days=8)


def _write(path: Path, payload: bytes = b"payload") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _age(path: Path, instant: datetime = OLD) -> None:
    timestamp = instant.timestamp()
    os.utime(path, (timestamp, timestamp))


def _age_reclaim_tree(path: Path, instant: datetime = OLD) -> None:
    for entry in [*path.rglob("*"), path]:
        _age(entry, instant)


def main() -> int:
    failures = []
    original_capture = home_reclaim_allocation_ownership.capture_reclaim_open_paths
    original_setting = home_reclaim._reclaim_setting
    with tempfile.TemporaryDirectory(prefix="spendguard-reclaim-test-") as temporary:
        reclaim_home = Path(temporary)
        home_reclaim_allocation_ownership.capture_reclaim_open_paths = lambda executable, **kwargs: set()
        try:
            old_execution = _write(reclaim_home / "delegate-executions" / "old" / "journal")
            _write(old_execution.parent / "state.json", json.dumps({"state": "success"}).encode())
            _age_reclaim_tree(old_execution.parent)
            recent_execution = _write(reclaim_home / "delegate-executions" / "recent" / "journal")
            old_worktree = _write(reclaim_home / "delegate-worktrees" / "old" / "tracked")
            owner = reclaim_home / "delegate-executions" / "worktree-owner"
            _write(owner / "state.json", json.dumps({"state": "success"}).encode())
            _write(owner / "worktree.json", json.dumps({"path": str(old_worktree.parent)}).encode())
            _age_reclaim_tree(owner)
            _age_reclaim_tree(old_worktree.parent, NOW - timedelta(days=3))
            cache_item = _write(reclaim_home / "distribution-checkouts" / "checkout" / "data")
            wheel_item = _write(reclaim_home / "distribution-wheels" / "wheel.whl")
            rotated = _write(reclaim_home / "lane_queue_archive.jsonl.2")
            live_log = _write(reclaim_home / "lane_queue_archive.jsonl")
            newest = _write(reclaim_home / "router_state.20261117T000000Z.save.json")
            older = _write(reclaim_home / "router_state.20261116T000000Z.worker-state.json")
            live_state = _write(reclaim_home / "router_state.json")
            backup_state = _write(reclaim_home / "router_state.json~")
            old_overage = _write(reclaim_home / "overage_events_cache.json")
            old_corrupt = _write(reclaim_home / "overage_events_cache.json.corrupt.old")
            recent_corrupt = _write(reclaim_home / "overage_events_cache.json.corrupt.recent")
            overage_cutoff = NOW - timedelta(days=home_reclaim.RECLAIM_DEFAULT_EPHEMERAL_DIRECTORIES[
                "legacy_overage_cache"]["max_age_days"])
            _age(old_overage, overage_cutoff - timedelta(seconds=1))
            _age(old_corrupt, overage_cutoff - timedelta(seconds=1))
            _age(recent_corrupt, overage_cutoff + timedelta(seconds=1))
            assert home_reclaim.RECLAIM_DEFAULT_EPHEMERAL_DIRECTORIES["legacy_overage_cache"]["max_age_days"] == 7

            dry = home_reclaim.reclaim_home_artifacts(home=str(reclaim_home), now_utc=NOW.isoformat())
            record_script_check(failures, "dry-run selects and counts bytes without deleting",
                                not dry["apply"] and dry["freed_bytes"] == 0 and dry["total_bytes"] > 0 and
                                old_execution.parent.exists() and cache_item.exists() and rotated.exists())
            expected_counts = {"delegate_worktrees": 1,
                               "distribution_checkouts": 1, "distribution_wheels": 1,
                               "rotated_logs": 0, "state_snapshots": 1, "legacy_overage_cache": 2}
            record_script_check(failures, "positive and negative selectors are exact",
                                all(dry["categories"][key]["count"] == value
                                    for key, value in expected_counts.items()) and
                                set(dry["categories"]["delegate_executions"]["items"]) ==
                                {str(old_execution.parent.resolve()), str(owner.resolve())} and
                                dry["categories"]["state_snapshots"]["items"] == [str(older.resolve())] and
                                recent_execution.exists() and live_log.exists() and newest.exists() and
                                live_state.exists() and backup_state.exists())

            applied = home_reclaim.reclaim_home_artifacts(apply=True, home=str(reclaim_home), now_utc=NOW.isoformat())
            record_script_check(failures, "apply compacts execution records and removes other selected units",
                                applied["freed_bytes"] > 0 and
                                delegate_record_archive_path(old_execution.parent).is_file() and
                                read_delegate_record_bytes(old_execution.parent, old_execution.name) == b"payload" and
                                applied["categories"]["delegate_executions"]["compacted"] == 2 and
                                not old_worktree.parent.exists() and
                                not cache_item.exists() and not wheel_item.exists() and rotated.exists() and
                                not old_overage.exists() and not old_corrupt.exists() and recent_corrupt.exists() and
                                not older.exists() and recent_execution.exists() and live_log.exists() and
                                newest.exists() and live_state.exists() and backup_state.exists())

            protected = [_write(reclaim_home / "spend.db"),
                         _write(reclaim_home / "snapshots" / "recovery.db"),
                         _write(reclaim_home / "another_live.json")]
            outside = _write(reclaim_home.parent / f"{reclaim_home.name}-outside")
            refused = []
            for path in (*protected, outside):
                try:
                    home_reclaim._assert_reclaim_path_safe(path, reclaim_home,
                                                           home_reclaim.RECLAIM_DEFAULT_PROTECTION)
                except home_reclaim.HomeReclaimRefusal:
                    refused.append(path)
            outside.unlink()
            record_script_check(failures, "guard refuses ledger, snapshot, live JSON, and outside paths",
                                refused == [*protected, outside])

            custom_unit = _write(reclaim_home / "jobs-custom" / "old" / "data").parent
            _age_reclaim_tree(custom_unit, NOW - timedelta(days=2))
            custom = {"custom_jobs": {"dirname": "jobs-custom", "max_age_days": 1, "enabled": True}}
            home_reclaim._reclaim_setting = lambda key, default, home: custom if key == "ephemeral" else default
            overridden = home_reclaim.reclaim_home_artifacts(home=str(reclaim_home), now_utc=NOW.isoformat())
            record_script_check(failures, "config override changes selection without source edits",
                                overridden["categories"]["custom_jobs"]["items"] ==
                                [str(custom_unit.resolve())])
            home_reclaim._reclaim_setting = original_setting

            owned = _write(reclaim_home / "delegate-executions" / "owned" / "journal").parent
            _write(owned / "state.json", json.dumps({"state": "success"}).encode())
            _age_reclaim_tree(owned)
            home_reclaim_allocation_ownership.capture_reclaim_open_paths = lambda executable, **kwargs: {(owned / "journal").resolve()}
            blocked = home_reclaim.reclaim_home_artifacts(apply=True, home=str(reclaim_home), now_utc=NOW.isoformat())
            record_script_check(failures, "lsof output blocks a live-owned ephemeral unit",
                                owned.exists() and blocked["categories"]["delegate_executions"]["count"] == 0 and
                                str(owned) not in blocked["categories"]["delegate_executions"]["items"] and
                                any("open file within candidate" in item["reason"] for item in blocked["refusals"]))
        finally:
            home_reclaim_allocation_ownership.capture_reclaim_open_paths = original_capture
            home_reclaim._reclaim_setting = original_setting

    import spendguard
    from spendguard.interface import mcp_server
    from spendguard.interface.capability_cli_callable_generation import registered_callable_cli_commands
    api_names = spendguard.CAPABILITY_API_COVERAGE["C283"]
    mcp_names = mcp_server.CAPABILITY_MCP_COVERAGE["C283"]
    record_script_check(failures, "capability SSOT generates CLI, API, and MCP parity",
                        "reclaim" in registered_callable_cli_commands() and len(api_names) == len(mcp_names) == 2 and
                        all(callable(getattr(spendguard, name)) for name in api_names) and
                        all(name in mcp_server._TOOLS for name in mcp_names))
    print(f"\n{'[FAIL]' if failures else 'OK'} test_home_reclaim: {len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
