"""Restore points disclose their path and indexed metadata."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-point-list-")

from datetime import date
from pathlib import Path
from uuid import uuid4
from spendguard import config
from spendguard.analyze.reconciliation.ledger_sync import true_down
from spendguard.manage.admission import budget_true_down as td

identity = uuid4().hex
since = date.today().isoformat()
td.record_true_down(since, identity, identity, 1, identity)
path = td.clear_true_down(since)
assert path, "clear must return the restore point path"
points = td.list_true_down_points()["points"]
point = next(item for item in points if item["path"] == str(path))
assert point["since"] == since and point["providers"] is None
assert point["created"]
index = config.HOME / "true-down-restore-points" / "restore-points.sqlite3"
index.write_bytes(b"invalid index")
assert td.list_true_down_points()["index_incomplete"]
while not td.maintain_true_down_restore_index_batch()["complete"]:
    pass
assert any(item["path"] == str(path) for item in td.list_true_down_points()["points"])
result = true_down(since=since, billed_rows={identity: []})
assert Path(result["restore_point"]).is_file()
assert any(item["path"] == result["restore_point"] for item in td.list_true_down_points()["points"])
print("OK true-down point path and index")
