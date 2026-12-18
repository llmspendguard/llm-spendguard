"""Retiring obsolete change capture must bound journal work without affecting events."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.store.money_ledger import ledger_rollup_capture as capture

BATCH_ROWS = 3
WRITES = 11


def check_retired_rollup_journal_drain():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE spend_events (day TEXT, org TEXT, team TEXT, project_primary TEXT, amount INTEGER)")
    capture.initialize_rollup_change_capture(connection)
    connection.executemany("INSERT INTO spend_events VALUES (?,?,?,?,?)",
                           [("2026-01-01", "org", "team", "project", value) for value in range(WRITES)])
    connection.commit()
    before = connection.execute("SELECT day, SUM(amount) FROM spend_events GROUP BY day").fetchall()
    assert capture.drain_retired_rollup_journal_batch(connection, batch_rows=BATCH_ROWS) == BATCH_ROWS
    assert connection.execute("SELECT COUNT(*) FROM rollup_event_change").fetchone()[0] == WRITES - BATCH_ROWS
    connection.executemany("INSERT INTO spend_events VALUES (?,?,?,?,?)",
                           [("2026-01-02", "org", "team", "project", value) for value in range(WRITES)])
    connection.commit()
    assert connection.execute("SELECT COUNT(*) FROM rollup_event_change").fetchone()[0] == WRITES - BATCH_ROWS
    assert connection.execute("SELECT day, SUM(amount) FROM spend_events WHERE day=? GROUP BY day",
                              ("2026-01-01",)).fetchall() == before
    while capture.drain_retired_rollup_journal_batch(connection, batch_rows=BATCH_ROWS):
        pass
    assert connection.execute("SELECT COUNT(*) FROM rollup_event_change").fetchone()[0] == 0
    assert len(connection.execute("SELECT * FROM spend_events").fetchall()) == WRITES * 2
    print("[OK] retired rollup journal drains in bounded batches and stays empty")


def check_retired_journal_daily_rollup_parity():
    from test_ledger_daily_rollup import (daily_guard_assert_root_reconciliation, daily_guard_fixture,
                                          daily_guard_verified_cache)

    with daily_guard_fixture() as (writer, days):
        daily_guard_verified_cache(writer, days[-1])
        capture.initialize_rollup_change_capture(writer._conn)
        writer._conn.commit()
        for value in range(WRITES):
            writer.record_event({"source": "journal-parity", "day": days[-1], "realtime_usd": str(value + 1)})
        writer._conn.commit()
        capture.drain_retired_rollup_journal_batch(writer._conn, batch_rows=BATCH_ROWS)
        for value in range(WRITES):
            writer.record_event({"source": "journal-after-retirement", "day": days[-1], "realtime_usd": str(value + 1)})
        writer._conn.commit()
        while capture.drain_retired_rollup_journal_batch(writer._conn, batch_rows=BATCH_ROWS):
            pass
        assert writer._conn.execute("SELECT COUNT(*) FROM rollup_event_change").fetchone()[0] == 0
        daily_guard_assert_root_reconciliation(writer, days[-1])
        daily_guard_verified_cache(writer, days[-1])
    print("[OK] daily rollup equals full heap rebuild after journal retirement")


def check_queue_tick_runs_ledger_maintenance_batches():
    from spendguard.manage.token_operations import lane_queue
    from spendguard.store import call_corpus, money_ledger

    with tempfile.TemporaryDirectory() as directory:
        database = Path(directory) / "ledger.sqlite"
        sqlite3.connect(database).close()
        with (patch.object(lane_queue.config, "db_path", return_value=database),
              patch.object(money_ledger, "maintain_closed_day_rollups", return_value={}),
              patch.object(money_ledger, "drain_retired_rollup_journal_batch", side_effect=[3, 3, 0], create=True) as journal,
              patch.object(call_corpus, "migrate_retained_content_batch", side_effect=[2, 2, 0], create=True) as content,
              patch.object(lane_queue, "_acquire_drain_lock", return_value=1),
              patch.object(lane_queue, "_release_drain_lock"),
              patch("spendguard.platform.home_reclaim.run_scheduled_home_reclaim", return_value={}),
              patch("spendguard.manage.admission.budget.retain_verified_full_snapshots", return_value={}),
              patch.object(lane_queue, "queue_management_plan", return_value={"ready_pending": 0}),
              patch.object(lane_queue, "reclaim_expired_leases", return_value={}) as reclaim,
              patch.object(lane_queue, "purge", return_value={}),
              patch.object(lane_queue, "queue_depth", return_value={"pending": 0})):
            lane_queue.manage_queue_tick(execute=False, process=False, background_maintenance=True)
            assert not journal.called and not content.called
            lane_queue.manage_queue_tick(execute=True, process=False, background_maintenance=True)
            assert journal.call_count == 3
            assert content.call_count == 3
            assert journal.call_args.args[0] is content.call_args.args[0]
            with (patch.object(money_ledger, "drain_retired_rollup_journal_batch", side_effect=RuntimeError("maintenance failure")),
                  patch.object(lane_queue.logging.getLogger(lane_queue.__name__), "exception") as log_failure):
                lane_queue.manage_queue_tick(execute=True, process=False, background_maintenance=True)
                log_failure.assert_called_once_with("Background maintenance failed: %s", "ledger")
                outcome = lane_queue.read_background_maintenance_status()["latest"]["retired_rollup_journal"]
                assert outcome["error"] == {"class": "RuntimeError", "message": "maintenance failure"}
            assert reclaim.call_count == 2
    print("[OK] queue manager invokes both maintenance batches only in execute mode")


if __name__ == "__main__":
    check_queue_tick_runs_ledger_maintenance_batches()
    check_retired_rollup_journal_drain()
    check_retired_journal_daily_rollup_parity()
