"""True-down restore points are durable, atomic, and restore exact correction rows."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-row-restore-")

from unittest.mock import patch
from datetime import datetime, timezone
import os
import sqlite3
import gzip
import json

from spendguard import budget, config
from spendguard.analyze.reconciliation.ledger_sync import true_down
from spendguard.ledger_writer import run_ledger_write
from spendguard.manage import admission
from spendguard.manage.admission import budget_true_down as td
from spendguard.platform.home_reclaim import (
    HomeReclaimRefusal, _assert_reclaim_path_safe, _resolved_reclaim_policy, _selected_reclaim_units,
)
from _script_checks import seed_test_spend_event


def correction_rows():
    return run_ledger_write(lambda: td.capture_true_down_rows(budget._ledger(), None, None))


td.record_true_down("2026-01-01", "restore-test-provider", "restore-test-model", 1, "restore-test-project")
before = correction_rows()
stored_columns = run_ledger_write(lambda: list(budget._ledger()._conn.execute("PRAGMA table_info(spend_events)")))
assert all(len(row) == len(stored_columns) for row in before)
full_rows = run_ledger_write(lambda: budget._ledger()._conn.execute("SELECT * FROM spend_events").fetchall())
actual_capture = td.capture_true_down_rows
lock_probes = []


def capture_while_competing_writer_is_blocked(ledger, since, providers):
    with sqlite3.connect(ledger.db_path, timeout=0) as contender:
        try:
            contender.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            assert error.sqlite_errorcode == sqlite3.SQLITE_BUSY
        else:
            raise AssertionError("restore-point capture did not reserve the SQLite writer")
    lock_probes.append(True)
    return actual_capture(ledger, since, providers)


with patch.object(td, "capture_true_down_rows", side_effect=capture_while_competing_writer_is_blocked):
    td.clear_true_down()
assert lock_probes
point = next((config.HOME / "true-down-restore-points").glob("*.json.gz"))
assert not correction_rows()
lock_probes.clear()
with patch.object(td, "capture_true_down_rows", side_effect=capture_while_competing_writer_is_blocked):
    assert td.restore_true_down_point(str(point))["restored"] == len(before)
assert lock_probes
assert correction_rows() == before
assert budget._ledger().verify_audit_chain()[0]

# Restore points produced before the projection fix include generated values in their rows.
existing_points = set((config.HOME / "true-down-restore-points").glob("*.json.gz"))
td.clear_true_down()
legacy_point, = set((config.HOME / "true-down-restore-points").glob("*.json.gz")) - existing_points
with gzip.open(legacy_point, "rt", encoding="utf-8") as source:
    legacy_payload = json.load(source)
legacy_payload["before"] = [list(row) for row in full_rows]
with gzip.open(legacy_point, "wt", encoding="utf-8") as target:
    json.dump(legacy_payload, target)
assert td.restore_true_down_point(str(legacy_point))["restored"] == len(before)
assert correction_rows() == before

seed_test_spend_event("2026-01-01", "restore-test-provider", "restore-test-model", "batch", 10,
                      "restore-test-project", conv="restore-test-conv", timestamp_suffix="T00:00:00+00:00",
                      source="test", dedup_fields=("day", "provider", "model", "kind", "cost", "conv"))
before_paths = set((config.HOME / "true-down-restore-points").glob("*.json.gz"))
true_down(since="2026-01-01", billed_rows={"restore-test-provider": []})
new_point, = set((config.HOME / "true-down-restore-points").glob("*.json.gz")) - before_paths
assert correction_rows() != before
assert td.restore_true_down_point(str(new_point))["restored"] == len(before)
assert correction_rows() == before
assert budget._ledger().verify_audit_chain()[0]

with patch.object(td, "persist_true_down_point", side_effect=OSError("storage unavailable")):
    try:
        td.clear_true_down()
    except OSError:
        pass
    else:
        raise AssertionError("unwritable restore point did not refuse the mutation")
assert correction_rows() == before

actual_persist = td.persist_true_down_point
calls = []


def fail_before_commit(payload, path=None):
    calls.append(path)
    if path is not None:
        raise OSError("simulated crash before commit")
    return actual_persist(payload, path)


with patch.object(td, "persist_true_down_point", side_effect=fail_before_commit):
    try:
        td.clear_true_down()
    except OSError:
        pass
    else:
        raise AssertionError("failed finalization did not refuse the mutation")
assert len(calls) == 2
assert correction_rows() == before
assert budget._ledger().verify_audit_chain()[0]

with patch.object(admission, "persist_true_down_point", side_effect=OSError("storage unavailable")):
    try:
        true_down(since="2026-01-01", billed_rows={"restore-test-provider": []})
    except OSError:
        pass
    else:
        raise AssertionError("true-down accepted an unwritable restore point")
assert correction_rows() == before

prepared_paths = set((config.HOME / "true-down-restore-points").glob("*.json.gz"))
with patch.object(admission, "persist_true_down_point", side_effect=fail_before_commit):
    try:
        true_down(since="2026-01-01", billed_rows={"restore-test-provider": []})
    except OSError:
        pass
    else:
        raise AssertionError("true-down committed after restore-point finalization failed")
prepared, = set((config.HOME / "true-down-restore-points").glob("*.json.gz")) - prepared_paths
assert correction_rows() == before
try:
    td.restore_true_down_point(str(prepared))
except ValueError:
    pass
else:
    raise AssertionError("restore accepted an unfinalized point")
assert correction_rows() == before
assert budget._ledger().verify_audit_chain()[0]
assert len(list((config.HOME / "snapshots").glob("*.db"))) == 1
selected = _selected_reclaim_units(config.HOME, _resolved_reclaim_policy(config.HOME), datetime.now(timezone.utc))
assert all(point not in candidates for candidates in selected.values())
os.utime(point, (0, 0))
policy = _resolved_reclaim_policy(config.HOME)
policy["caches"]["explicit_restore_target"] = {"dirname": point.parent.name, "enabled": True}
selected = _selected_reclaim_units(config.HOME, policy, datetime.now(timezone.utc))
assert point in selected["explicit_restore_target"]
try:
    _assert_reclaim_path_safe(point, config.HOME, policy["protection"])
except HomeReclaimRefusal:
    pass
else:
    raise AssertionError("aged restore point was not protected from reclaim")
print("OK test_true_down_row_restore")
