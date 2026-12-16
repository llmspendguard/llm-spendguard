"""Reclaim redundant rebuildable Claude Code state generations."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-claudecode-history-")

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from unittest.mock import patch

from spendguard.platform import home_reclaim, home_reclaim_allocation_ownership, home_reclaim_scan

EXPECTED_RECLAIM_HISTORY_BATCH_SIZE = 32
HISTORY_BATCH_OVERFLOW = 2


def test_claudecode_history_reclaim_keeps_rotated_backup():
    with tempfile.TemporaryDirectory(prefix="sg-history-") as temporary:
        home = Path(temporary)
        live = home / "claudecode_state.json"
        previous = home / "claudecode_state.json~"
        historical = home / "claudecode_state.20261214T000000Z.claudecode-state.json"
        unrelated = home / "router_state.20261214T000000Z.save.json"
        for path in (live, previous, historical, unrelated):
            path.write_text(path.name)
        with patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths", return_value=set()):
            report = home_reclaim.reclaim_home_artifacts(apply=True, home=str(home))
        assert report["categories"]["state_snapshots"]["deleted"] == 1, report
        assert not historical.exists()
        assert all(path.read_text() == path.name for path in (live, previous, unrelated))


def test_claudecode_history_batches_and_preserves_a_generation_without_backup():
    with tempfile.TemporaryDirectory(prefix="sg-history-batch-") as temporary:
        home = Path(temporary)
        count = EXPECTED_RECLAIM_HISTORY_BATCH_SIZE + HISTORY_BATCH_OVERFLOW
        timestamp = datetime.now(timezone.utc)
        snapshots = []
        for offset in range(count):
            stamp = (timestamp - timedelta(seconds=offset)).strftime("%Y%m%dT%H%M%SZ")
            path = home / f"claudecode_state.{stamp}.claudecode-state.json"
            path.touch()
            snapshots.append(path)
        policy = home_reclaim.RECLAIM_DEFAULT_STATE_SNAPSHOTS
        select = lambda: home_reclaim_scan.reclaim_expired_state_snapshots(
            home, policy, home_reclaim.HomeReclaimRefusal)
        assert len(select()) == count - policy["keep_per_module"]
        (home / "claudecode_state.json~").touch()
        selected = select()
        assert len(selected) == EXPECTED_RECLAIM_HISTORY_BATCH_SIZE
        for path in selected:
            path.unlink()
        assert set(select()) == set(snapshots) - set(selected)


if __name__ == "__main__":
    test_claudecode_history_reclaim_keeps_rotated_backup()
    test_claudecode_history_batches_and_preserves_a_generation_without_backup()
    print("OK test_claudecode_history_reclaim")
