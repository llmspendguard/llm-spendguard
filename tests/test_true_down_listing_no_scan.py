"""Restore point requests never scan or rebuild a missing or partial index."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-restore-list-no-scan-")

import gzip
import json
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from spendguard import config
from spendguard.manage.admission import budget_true_down as td

directory = config.HOME / "true-down-restore-points"
directory.mkdir(parents=True)
for _ in range(2):
    with gzip.open(directory / (uuid4().hex + ".json.gz"), "wt") as point:
        json.dump({"since": None, "providers": None}, point)
with patch.object(Path, "glob", side_effect=AssertionError("request scanned")), \
        patch.object(gzip, "open", side_effect=AssertionError("request opened point")):
    assert td.list_true_down_points() == {"points": [], "index_incomplete": True}
assert not td.maintain_true_down_restore_index_batch()["complete"]
with patch.object(Path, "glob", side_effect=AssertionError("request scanned")), \
        patch.object(gzip, "open", side_effect=AssertionError("request opened point")):
    partial = td.list_true_down_points()
assert partial["index_incomplete"] and len(partial["points"]) == 1
while not td.maintain_true_down_restore_index_batch()["complete"]:
    pass
assert not td.list_true_down_points()["index_incomplete"]
(directory / "restore-points.sqlite3").write_bytes(b"corrupt")
with patch.object(Path, "glob", side_effect=AssertionError("request scanned")):
    assert td.list_true_down_points() == {"points": [], "index_incomplete": True}
assert (directory / "restore-points.sqlite3").read_bytes() == b"corrupt"
print("OK restore listing never scans")
