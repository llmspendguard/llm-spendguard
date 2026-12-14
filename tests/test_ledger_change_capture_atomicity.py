"""Differential transaction and mutation-path coverage for rollup capture."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-ledger-change-capture-atomicity-")
import sqlite3
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from spendguard import budget, config, ledger, migrate_charges
from spendguard.store.money_ledger import ledger_rollup_capture as capture
from spendguard.store.money_ledger.ledger import SPEND_EVENT_NANO_COLUMNS, _initialize_spend_event_nano_schema

CAPTURE_MATRIX_DAY = "2001-01-01"
CAPTURE_MATRIX_OTHER_DAY = "2001-01-02"
CAPTURE_MATRIX_SCOPE = ("matrix-org", "matrix-team", "matrix-project")
CAPTURE_MATRIX_SOURCE = "capture-matrix"
CAPTURE_MATRIX_DATABASE = "capture.sqlite"
CAPTURE_MATRIX_AMOUNT = "2"
CAPTURE_MATRIX_CORRECTED_AMOUNT = "4"
CAPTURE_MATRIX_ROWS = ("single insert", "bulk insert", "in-place update", "moved day", "delete",
                       "upsert", "correction", "uncommitted", "rollback", "close")
CAPTURE_MATRIX_NEGATIVE = frozenset(("uncommitted", "rollback", "close"))
CAPTURE_MATRIX_PUBLISHERS = ("publisher-a", "publisher-b")
CAPTURE_MATRIX_HISTORICAL_SCHEMAS = ("ledger_schema_ba906d5b.sql", "ledger_schema_e7bfc413.sql")
CAPTURE_MATRIX_TRIGGER = {
    "single insert": "rollup_capture_insert", "bulk insert": "rollup_capture_insert",
    "in-place update": "rollup_capture_update", "moved day": "rollup_capture_update",
    "delete": "rollup_capture_delete",
    "upsert": "rollup_capture_update", "correction": "rollup_capture_insert",
    "uncommitted": "rollup_capture_update", "rollback": "rollup_capture_update",
    "close": "rollup_capture_update",
}


def capture_matrix_aggregate(connection):
    """Compute independent count and money aggregates for every day and scope."""
    return {tuple(row[:4]): tuple(row[4:]) for row in connection.execute(
        "SELECT day,org,team,project_primary,COUNT(*),SUM(COALESCE(realtime_usd_nano,0)) "
        "FROM spend_events GROUP BY day,org,team,project_primary")}


def capture_matrix_changed(before, after):
    return {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}


def capture_matrix_journal(connection):
    return {tuple(row) for row in connection.execute(
        f"SELECT day,org,team,project_primary FROM {capture.ROLLUP_CHANGE_TABLE}")}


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
            connection.execute(f"DELETE FROM {capture.ROLLUP_CHANGE_TABLE}")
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
                pending_capture = capture_matrix_journal(connection)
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
            captured = capture_matrix_journal(observer)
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
            connection.execute(f"DELETE FROM {capture.ROLLUP_CHANGE_TABLE}")
            connection.execute("INSERT OR IGNORE INTO spend_events(id,day) VALUES (?,?)",
                               (CAPTURE_MATRIX_SOURCE, CAPTURE_MATRIX_OTHER_DAY))
            assert not capture_matrix_journal(connection)
            connection.execute("SAVEPOINT capture_matrix_savepoint")
            connection.execute("UPDATE spend_events SET org=? WHERE id=?",
                               (CAPTURE_MATRIX_SCOPE[1], CAPTURE_MATRIX_SOURCE))
            assert len(capture_matrix_journal(connection)) == 2
            connection.execute("ROLLBACK TO SAVEPOINT capture_matrix_savepoint")
            connection.execute("RELEASE SAVEPOINT capture_matrix_savepoint")
            assert not capture_matrix_journal(connection)
            connection.execute("ALTER TABLE spend_events DROP COLUMN batch_usd_nano")
            assert not capture.rollup_capture_trust(connection)[0]
            connection.execute("DROP TRIGGER rollup_capture_insert")
            capture.initialize_rollup_change_capture(connection)
            assert capture.rollup_capture_trust(connection) == (False, "full rebuild required")
            connection.execute("INSERT INTO spend_events(id,day) VALUES (?,?)",
                               (CAPTURE_MATRIX_CORRECTED_AMOUNT, CAPTURE_MATRIX_OTHER_DAY))
            assert (CAPTURE_MATRIX_OTHER_DAY, None, None, None) in capture_matrix_journal(connection)
            print("[OK] ignored duplicate, scope move, savepoint, drop column, trigger repair")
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
            expected = capture._rollup_capture_trigger_statements()
            assert all(capture._rollup_capture_catalogue(connection).get(name) == sql
                       for name, sql in expected.items())
            for action in ("insert", "update", "delete"):
                assert f"rollup_dirty_event_{action}" in capture._rollup_capture_catalogue(connection)
            assert not capture.rollup_capture_trust(connection)[0]
            connection.execute(f"DELETE FROM {capture.ROLLUP_CHANGE_TABLE}")
            connection.execute("INSERT INTO spend_events(id,day) VALUES (?,?)",
                               (CAPTURE_MATRIX_CORRECTED_AMOUNT, CAPTURE_MATRIX_OTHER_DAY))
            assert (CAPTURE_MATRIX_OTHER_DAY, None, None, None) in capture_matrix_journal(connection)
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
                writer.record_event({"source": CAPTURE_MATRIX_SOURCE, "day": CAPTURE_MATRIX_DAY,
                                     "realtime_usd": CAPTURE_MATRIX_AMOUNT})
                assert any(row[0] == CAPTURE_MATRIX_DAY for row in capture_matrix_journal(writer._conn)), fixture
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
        assert (CAPTURE_MATRIX_DAY, None, None, None) in capture_matrix_journal(connection)
        assert not capture.rollup_capture_trust(connection)[0]
        print("[OK] calls-only nano backfill installs capture before writing")


def check_rollup_publisher_competing_connections():
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-publisher-race-") as directory:
        path = Path(directory) / CAPTURE_MATRIX_DATABASE
        writer = ledger.SpendLedger(path, owned_connection=config.open_ledger_connection(path))
        writer._conn.close()
        barrier = threading.Barrier(len(CAPTURE_MATRIX_PUBLISHERS))
        outcomes = []

        def capture_matrix_claim_contender(owner):
            connection = sqlite3.connect(path)
            try:
                barrier.wait()
                try:
                    capture.claim_rollup_publisher(connection, owner)
                    capture.advance_rollup_published_frontier(connection, owner, 0)
                    connection.commit()
                    outcomes.append((owner, "won"))
                except sqlite3.IntegrityError:
                    connection.rollback()
                    outcomes.append((owner, "lost"))
            finally:
                connection.close()

        threads = [threading.Thread(target=capture_matrix_claim_contender, args=(owner,))
                   for owner in CAPTURE_MATRIX_PUBLISHERS]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert sorted(outcome for _, outcome in outcomes) == ["lost", "won"], outcomes
        with sqlite3.connect(path) as connection:
            owners = connection.execute(f"SELECT owner FROM {capture.ROLLUP_PUBLISHER_LEASE_TABLE}").fetchall()
            loser = next(owner for owner, outcome in outcomes if outcome == "lost")
            try:
                capture.advance_rollup_published_frontier(connection, loser, 1)
            except sqlite3.IntegrityError:
                pass
            else:
                raise AssertionError("non-owner advanced frontier")
        assert owners == [(next(owner for owner, outcome in outcomes if outcome == "won"),)], owners
        print("[OK] competing publisher connections: exactly one winner")


if __name__ == "__main__":
    check_rollup_capture_differential_matrix()
    check_rollup_capture_schema_and_transactions()
    check_rollup_capture_charges_cutover()
    check_rollup_capture_historical_schema()
    check_rollup_capture_calls_only_nano_backfill()
    check_rollup_publisher_competing_connections()
