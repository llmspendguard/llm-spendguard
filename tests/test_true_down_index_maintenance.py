"""Legacy restore points are indexed incrementally by the maintenance owner."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-true-down-maintenance-")

import gzip
from concurrent.futures import ThreadPoolExecutor
import json
from unittest.mock import patch
from uuid import uuid4

from spendguard import config
from spendguard.manage.admission import budget_true_down as td
from spendguard.manage import admission
from spendguard.manage.token_operations import lane_queue

directory = config.HOME / "true-down-restore-points"
directory.mkdir(parents=True)
for _ in range(3):
    with gzip.open(directory / (uuid4().hex + ".json.gz"), "wt") as point:
        json.dump({"since": "2026-01-01", "providers": None}, point)
with patch.object(gzip, "open", wraps=gzip.open) as opened:
    result = td.maintain_true_down_restore_index_batch()
    assert opened.call_count <= 1
assert not result["complete"]
try:
    td.list_true_down_points()
except RuntimeError as error:
    assert "backfill" in str(error)
else:
    raise AssertionError("incomplete index must report pending backfill")
with patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
        patch.object(lane_queue, "_release_drain_lock"), \
        patch.object(lane_queue, "maintain_retired_ledger_storage", return_value={}), \
        patch.object(lane_queue, "maintain_queue_archive_index_batch", return_value={}), \
        patch("spendguard.platform.run_scheduled_home_reclaim", return_value={}), \
        patch.object(admission, "retain_verified_full_snapshots", return_value={}):
    assert not lane_queue.run_queue_background_maintenance()
    status = lane_queue.read_background_maintenance_status()["latest"]["true_down_restore_index_backfill"]
    assert status["result"]["action"] == "restore_index_backfill"
    assert not status["result"]["complete"]
while not td.maintain_true_down_restore_index_batch()["complete"]:
    pass
assert len(td.list_true_down_points()) == 3
with ThreadPoolExecutor(max_workers=4) as pool:
    paths = list(pool.map(lambda _: td.persist_true_down_point({"since": None, "providers": None}), range(12)))
indexed = {point["path"] for point in td.list_true_down_points()}
assert {str(path) for path in paths} <= indexed
print("OK bounded true-down index maintenance")
