"""Differential transaction and mutation-path coverage for rollup capture."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-ledger-change-capture-atomicity-")
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard import budget, config, ledger, migrate_charges
from spendguard.store.money_ledger import ledger_daily_rollup as capture
from spendguard.store.money_ledger.ledger import SPEND_EVENT_NANO_COLUMNS, _initialize_spend_event_nano_schema

CAPTURE_MATRIX_DAY = "2001-01-01"
CAPTURE_MATRIX_OPEN_DAY = "9999-12-31"
CAPTURE_MATRIX_OTHER_DAY = "2001-01-02"
CAPTURE_MATRIX_SCOPE = ("matrix-org", "matrix-team", "matrix-project")
CAPTURE_MATRIX_SOURCE = "capture-matrix"
CAPTURE_MATRIX_DATABASE = "capture.sqlite"
CAPTURE_MATRIX_AMOUNT = "2"
CAPTURE_MATRIX_CORRECTED_AMOUNT = "4"
CAPTURE_MATRIX_ROWS = ("single insert", "bulk insert", "in-place update", "moved day", "delete",
                       "upsert", "correction", "uncommitted", "rollback", "close")
CAPTURE_MATRIX_NEGATIVE = frozenset(("uncommitted", "rollback", "close"))
CAPTURE_MATRIX_HISTORICAL_SCHEMAS = ("ledger_schema_ba906d5b.sql", "ledger_schema_e7bfc413.sql")
CAPTURE_MATRIX_TRIGGER = {
    "single insert": "rollup_dirty_event_insert", "bulk insert": "rollup_dirty_event_insert",
    "in-place update": "rollup_dirty_event_update", "moved day": "rollup_dirty_event_update",
    "delete": "rollup_dirty_event_delete",
    "upsert": "rollup_dirty_event_update", "correction": "rollup_dirty_event_insert",
    "uncommitted": "rollup_dirty_event_update", "rollback": "rollup_dirty_event_update",
    "close": "rollup_dirty_event_update",
}


def capture_matrix_aggregate(connection):
    """Compute independent count and money aggregates for every day and scope."""
    return {tuple(row[:4]): tuple(row[4:]) for row in connection.execute(
        "SELECT day,org,team,project_primary,COUNT(*),SUM(COALESCE(realtime_usd_nano,0)) "
        "FROM spend_events GROUP BY day,org,team,project_primary")}


def capture_matrix_changed(before, after):
    return {key[0] for key in before.keys() | after.keys() if before.get(key) != after.get(key)}


def capture_matrix_dirty_days(connection):
    return {row[0] for row in connection.execute(
        f"SELECT day FROM {capture.ROLLUP_DIRTY_DAY_TABLE}")}


def capture_matrix_run(scenario, suppress_capture=False):
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-capture-matrix-") as directory:
        path = Path(directory) / CAPTURE_MATRIX_DATABASE
        writer = ledger.SpendLedger(path, owned_connection=config.open_ledger_connection(path))
        connection = writer._conn
        observer = sqlite3.connect(path)
        try:
            identifier = writer.record_event({"source": CAPTURE_MATRIX_SOURCE, "day": CAPTURE_MATRIX_DAY,
                                              "org": CAPTURE_MATRIX_SCOPE[0], "team": CAPTURE_MATRIX_SCOPE[1],
                                              "project_primary": CAPTURE_MATRIX_SCOPE[2],
                                              "realtime_usd": CAPTURE_MATRIX_AMOUNT})
            connection.execute(f"UPDATE {capture.ROLLUP_STATE_TABLE} SET open_day=?", (CAPTURE_MATRIX_OPEN_DAY,))
            connection.execute(f"DELETE FROM {capture.ROLLUP_DIRTY_DAY_TABLE}")
            connection.commit()
            if suppress_capture:
                name = CAPTURE_MATRIX_TRIGGER[scenario]
                connection.execute('DROP TRIGGER "' + name.replace('"', '""') + '"')
                connection.commit()
            before = capture_matrix_aggregate(observer)
            values = (CAPTURE_MATRIX_OTHER_DAY, *CAPTURE_MATRIX_SCOPE, identifier)
            if scenario == "single insert":
                connection.execute("INSERT INTO spend_events(id,day,org,team,project_primary,realtime_usd_nano) "
                                   "VALUES (?,?,?,?,?,?)", (scenario, *values[:-1], 1))
            elif scenario == "bulk insert":
                connection.execute("INSERT INTO spend_events(id,day,org,team,project_primary,realtime_usd_nano) "
                                   "VALUES (?,?,?,?,?,?),(?,?,?,?,?,?)",
                                   (f"{scenario}-1", *values[:-1], 1, f"{scenario}-2", *values[:-1], 2))
            elif scenario in ("in-place update", "uncommitted", "rollback", "close"):
                connection.execute("UPDATE spend_events SET realtime_usd_nano=realtime_usd_nano+1 WHERE id=?",
                                   (identifier,))
            elif scenario == "moved day":
                connection.execute("UPDATE spend_events SET day=? WHERE id=?", (CAPTURE_MATRIX_OTHER_DAY, identifier))
            elif scenario == "delete":
                connection.execute("DELETE FROM spend_events WHERE id=?", (identifier,))
            elif scenario == "upsert":
                connection.execute("INSERT INTO spend_events(id,day,org,team,project_primary,realtime_usd_nano) "
                                   "VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET day=excluded.day, "
                                   "realtime_usd_nano=excluded.realtime_usd_nano", (identifier, *values[:-1], 1))
            elif scenario == "correction":
                writer.adjust(identifier, {"realtime_usd": CAPTURE_MATRIX_CORRECTED_AMOUNT})
            if scenario in CAPTURE_MATRIX_NEGATIVE:
                pending_delta = capture_matrix_changed(before, capture_matrix_aggregate(connection))
                pending_capture = capture_matrix_dirty_days(connection)
                assert pending_delta, scenario
                if not suppress_capture:
                    assert pending_delta <= pending_capture, (scenario, pending_capture, pending_delta)
                if scenario == "rollback":
                    connection.rollback()
                elif scenario == "close":
                    connection.close()
            else:
                connection.commit()
            changed = capture_matrix_changed(before, capture_matrix_aggregate(observer))
            captured = capture_matrix_dirty_days(observer)
            if suppress_capture:
                return (pending_capture != pending_delta if scenario in CAPTURE_MATRIX_NEGATIVE
                        else captured != changed)
            assert changed <= captured, (scenario, captured, changed)
            assert bool(changed) == (scenario not in CAPTURE_MATRIX_NEGATIVE), scenario
            return True
        finally:
            observer.close()
            connection.close()


def check_rollup_capture_differential_matrix():
    for scenario in CAPTURE_MATRIX_ROWS:
        assert capture_matrix_run(scenario), scenario
        assert capture_matrix_run(scenario, suppress_capture=True), f"mutation survived: {scenario}"
        print(f"[OK] {scenario}: differential and capture-removal mutation")


def check_rollup_capture_schema_and_transactions():
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-capture-schema-") as directory:
        path = Path(directory) / CAPTURE_MATRIX_DATABASE
        writer = ledger.SpendLedger(path, owned_connection=config.open_ledger_connection(path))
        connection = writer._conn
        try:
            connection.execute("INSERT INTO spend_events(id,day,org) VALUES (?,?,?)",
                               (CAPTURE_MATRIX_SOURCE, CAPTURE_MATRIX_DAY, CAPTURE_MATRIX_SCOPE[0]))
            connection.execute(f"UPDATE {capture.ROLLUP_STATE_TABLE} SET open_day=?", (CAPTURE_MATRIX_OPEN_DAY,))
            connection.execute(f"DELETE FROM {capture.ROLLUP_DIRTY_DAY_TABLE}")
            connection.execute("INSERT OR IGNORE INTO spend_events(id,day) VALUES (?,?)",
                               (CAPTURE_MATRIX_SOURCE, CAPTURE_MATRIX_OTHER_DAY))
            assert not capture_matrix_dirty_days(connection)
            connection.execute("SAVEPOINT capture_matrix_savepoint")
            connection.execute("UPDATE spend_events SET org=? WHERE id=?",
                               (CAPTURE_MATRIX_SCOPE[1], CAPTURE_MATRIX_SOURCE))
            assert capture_matrix_dirty_days(connection) == {CAPTURE_MATRIX_DAY}
            connection.execute("ROLLBACK TO SAVEPOINT capture_matrix_savepoint")
            connection.execute("RELEASE SAVEPOINT capture_matrix_savepoint")
            assert not capture_matrix_dirty_days(connection)
            print("[OK] ignored duplicate, scope move and savepoint")
        finally:
            connection.close()


def check_closed_day_counter_transactional_marking():
    with tempfile.TemporaryDirectory(prefix="spendguard-closed-day-counter-") as directory:
        path = Path(directory) / CAPTURE_MATRIX_DATABASE
        writer = ledger.SpendLedger(path, owned_connection=config.open_ledger_connection(path))
        connection = writer._conn
        try:
            connection.execute(f"UPDATE {capture.ROLLUP_STATE_TABLE} SET open_day=?", (CAPTURE_MATRIX_OPEN_DAY,))
            initial = capture.read_closed_day_change_counter(connection)
            connection.execute("INSERT INTO spend_events(id,day) VALUES (?,?)",
                               (CAPTURE_MATRIX_SOURCE, CAPTURE_MATRIX_OPEN_DAY))
            assert capture.read_closed_day_change_counter(connection) == initial
            connection.execute("SAVEPOINT counter_mark")
            connection.execute("INSERT INTO spend_events(id,day) VALUES (?,?)",
                               (CAPTURE_MATRIX_CORRECTED_AMOUNT, CAPTURE_MATRIX_DAY))
            assert capture.read_closed_day_change_counter(connection) > initial
            connection.execute("ROLLBACK TO SAVEPOINT counter_mark")
            connection.execute("RELEASE SAVEPOINT counter_mark")
            assert capture.read_closed_day_change_counter(connection) == initial
            capture.mark_rollup_day_dirty(connection, CAPTURE_MATRIX_DAY, CAPTURE_MATRIX_OPEN_DAY)
            marked = capture.read_closed_day_change_counter(connection)
            assert marked > initial
            capture.mark_rollup_day_dirty(connection, CAPTURE_MATRIX_DAY, CAPTURE_MATRIX_OPEN_DAY)
            assert capture.read_closed_day_change_counter(connection) > marked
        finally:
            connection.close()


def check_closed_day_counter_stale_frontier_and_projection_markers():
    from datetime import datetime, timedelta, timezone
    from spendguard.store.money_ledger import ledger_push_rollup, ledger_receipt_est_rollup
    today = datetime.now(timezone.utc).date()
    yesterday = (today - timedelta(days=1)).isoformat()
    open_day = today.isoformat()
    with tempfile.TemporaryDirectory(prefix="spendguard-counter-frontier-") as directory:
        path = Path(directory) / CAPTURE_MATRIX_DATABASE
        writer = ledger.SpendLedger(path, owned_connection=config.open_ledger_connection(path))
        connection = writer._conn
        try:
            connection.execute(f"UPDATE {capture.ROLLUP_STATE_TABLE} SET open_day=NULL")
            initial = capture.read_closed_day_change_counter(connection)
            connection.execute(f"INSERT INTO {capture.ROLLUP_DIRTY_DAY_TABLE}(day,revision) VALUES (?,1)",
                               (open_day,))
            assert capture.read_closed_day_change_counter(connection) == initial
            connection.execute(f"UPDATE {capture.ROLLUP_DIRTY_DAY_TABLE} SET revision=revision+1 WHERE day=?",
                               (open_day,))
            assert capture.read_closed_day_change_counter(connection) == initial
            connection.execute("INSERT INTO spend_events(id,day) VALUES (?,?)", (CAPTURE_MATRIX_SOURCE, yesterday))
            assert capture.read_closed_day_change_counter(connection) > initial
            connection.execute(f"UPDATE {capture.ROLLUP_STATE_TABLE} SET open_day=?", (yesterday,))
            previous = capture.read_closed_day_change_counter(connection)
            connection.execute("UPDATE spend_events SET org=? WHERE id=?", (CAPTURE_MATRIX_SCOPE[0], CAPTURE_MATRIX_SOURCE))
            assert capture.read_closed_day_change_counter(connection) > previous
            previous = capture.read_closed_day_change_counter(connection)
            connection.execute("SAVEPOINT counter_delete")
            connection.execute("DELETE FROM spend_events WHERE id=?", (CAPTURE_MATRIX_SOURCE,))
            assert capture.read_closed_day_change_counter(connection) > previous
            connection.execute("ROLLBACK TO SAVEPOINT counter_delete")
            connection.execute("RELEASE SAVEPOINT counter_delete")
            assert capture.read_closed_day_change_counter(connection) == previous
            connection.execute("INSERT INTO spend_events(id,day) VALUES (?,?)", (CAPTURE_MATRIX_OTHER_DAY, open_day))
            assert capture.read_closed_day_change_counter(connection) == previous
            for dirty_table, state_table in (
                (ledger_push_rollup.PUSH_ROLLUP_DIRTY_TABLE, ledger_push_rollup.PUSH_ROLLUP_STATE_TABLE),
                (ledger_receipt_est_rollup.RECEIPT_EST_DIRTY_TABLE, ledger_receipt_est_rollup.RECEIPT_EST_STATE_TABLE),
            ):
                ledger_push_rollup.initialize_daily_projection_state(connection, dirty_table, state_table, dirty_table)
                connection.execute(f"DELETE FROM {dirty_table}")
                previous = capture.read_closed_day_change_counter(connection)
                connection.execute(f"INSERT INTO {dirty_table}(day) VALUES (?)", (open_day,))
                assert capture.read_closed_day_change_counter(connection) == previous
                connection.execute("SAVEPOINT projection_counter")
                connection.execute(f"INSERT INTO {dirty_table}(day) VALUES (?)", (yesterday,))
                assert capture.read_closed_day_change_counter(connection) > previous
                connection.execute("ROLLBACK TO SAVEPOINT projection_counter")
                connection.execute("RELEASE SAVEPOINT projection_counter")
                assert capture.read_closed_day_change_counter(connection) == previous
        finally:
            connection.close()


def check_rollup_capture_charges_cutover():
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-capture-cutover-") as directory:
        path = Path(directory) / CAPTURE_MATRIX_DATABASE
        writer = ledger.SpendLedger(path, owned_connection=config.open_ledger_connection(path))
        writer.record_event({"source": CAPTURE_MATRIX_SOURCE, "day": CAPTURE_MATRIX_DAY,
                             "realtime_usd": CAPTURE_MATRIX_AMOUNT})
        writer._conn.execute("CREATE TABLE charges(ts,day,provider,model,kind,cost,project,conv_id,key_fp)")
        writer._conn.execute("INSERT INTO charges VALUES (?,?,?,?,?,?,?,?,?)",
                             (CAPTURE_MATRIX_DAY, CAPTURE_MATRIX_DAY, CAPTURE_MATRIX_SOURCE,
                              CAPTURE_MATRIX_SOURCE, "realtime", 1, "", "", ""))
        writer._conn.commit()
        writer._conn.close()
        with patch.object(budget, "snapshot", return_value=None):
            result = migrate_charges.run_cutover(db_path=path)
        assert result["migrated"] == 1, result
        connection = config.open_ledger_connection(path)
        try:
            names = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='spend_events'")}
            assert set(CAPTURE_MATRIX_TRIGGER.values()) <= names
            connection.execute(f"UPDATE {capture.ROLLUP_STATE_TABLE} SET open_day=?", (CAPTURE_MATRIX_OPEN_DAY,))
            connection.execute(f"DELETE FROM {capture.ROLLUP_DIRTY_DAY_TABLE}")
            connection.execute("INSERT INTO spend_events(id,day) VALUES (?,?)",
                               (CAPTURE_MATRIX_CORRECTED_AMOUNT, CAPTURE_MATRIX_OTHER_DAY))
            assert CAPTURE_MATRIX_OTHER_DAY in capture_matrix_dirty_days(connection)
            print("[OK] nonempty charges cutover restores live capture")
        finally:
            connection.close()


def check_rollup_capture_historical_schema():
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-capture-history-") as directory:
        for fixture in CAPTURE_MATRIX_HISTORICAL_SCHEMAS:
            path = Path(directory) / (fixture + ".sqlite")
            schema = (Path(__file__).parent / "fixtures" / fixture).read_text(encoding="utf-8")
            with sqlite3.connect(path) as connection:
                connection.executescript(schema)
            writer = ledger.SpendLedger(path, owned_connection=config.open_ledger_connection(path))
            try:
                writer._conn.execute(f"UPDATE {capture.ROLLUP_STATE_TABLE} SET open_day=?", (CAPTURE_MATRIX_OPEN_DAY,))
                writer.record_event({"source": CAPTURE_MATRIX_SOURCE, "day": CAPTURE_MATRIX_DAY,
                                     "realtime_usd": CAPTURE_MATRIX_AMOUNT})
                assert CAPTURE_MATRIX_DAY in capture_matrix_dirty_days(writer._conn), fixture
            finally:
                writer._conn.close()
    print("[OK] historical ledgers migrate and capture")



def check_rollup_capture_calls_only_nano_backfill():
    with sqlite3.connect(":memory:") as connection:
        money = ",".join(f'"{name}" TEXT' for name in SPEND_EVENT_NANO_COLUMNS)
        connection.execute(f"CREATE TABLE spend_events (id TEXT, day TEXT, org TEXT, team TEXT, "
                           f"project_primary TEXT, {money})")
        connection.execute("INSERT INTO spend_events(id,day,realtime_usd) VALUES (?,?,?)",
                           (CAPTURE_MATRIX_SOURCE, CAPTURE_MATRIX_DAY, CAPTURE_MATRIX_AMOUNT))
        _initialize_spend_event_nano_schema(connection)
        assert connection.execute("SELECT realtime_usd_nano FROM spend_events").fetchone()[0] is not None
        print("[OK] calls-only nano backfill completes without a memo")

if __name__ == "__main__":
    check_rollup_capture_differential_matrix()
    check_rollup_capture_schema_and_transactions()
    check_closed_day_counter_transactional_marking()
    check_closed_day_counter_stale_frontier_and_projection_markers()
    check_rollup_capture_charges_cutover()
    check_rollup_capture_historical_schema()
    check_rollup_capture_calls_only_nano_backfill()
