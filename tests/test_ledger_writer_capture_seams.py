"""Trace exercised event writers; named omissions remain UNREVIEWED."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-ledger-writer-capture-seams-")
import re
import os
import importlib.util
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard import config, ledger
from spendguard.analyze.assurance.ledger_performance_benchmark import _populate_ledger_performance_fixture
from spendguard.store.money_ledger import ledger_daily_rollup as capture

SEAM_DATABASE = "writer-seam.sqlite"
SEAM_DAY = "2001-01-01"
SEAM_OPEN_DAY = "9999-12-31"
SEAM_PERIOD = "2001-01"
SEAM_SOURCE = "writer-seam"
SEAM_AMOUNT = "1"
SEAM_CHANGED_AMOUNT = "2"
SEAM_PROJECT = "seam-project"
SEAM_BENCHMARK_PROFILE = {"volume": 1, "call_mix": {"seam-model": 1}, "token_sizes": [1],
                          "arrival_gaps_s": [0]}
SEAM_INSERT_ID = "seam-insert"
SEAM_TRIGGER_PROBE_TABLE = "seam_trigger_probe"
SEAM_TRIGGER_PROBE_TRIGGER = "seam_trigger_probe_after"
SEAM_CAPTURE_TRIGGER = {"record": "rollup_dirty_event_insert", "update": "rollup_dirty_event_update",
                        "retag": "rollup_dirty_event_update", "lock": "rollup_dirty_event_update",
                        "delete": "rollup_dirty_event_delete"}
SEAM_UNREVIEWED = ()


def seam_assert_plain_event_writes(traces):
    for statement in traces:
        tokens = re.findall(r"[A-Z_]+", statement.upper())
        if "SPEND_EVENTS" in tokens and tokens[0] in ("INSERT", "UPDATE", "DELETE", "REPLACE"):
            assert tokens[0] != "REPLACE" and "CONFLICT" not in tokens, statement
            assert not any(tokens[index:index + 2] in (["OR", "REPLACE"], ["OR", "IGNORE"])
                           for index in range(len(tokens) - 1)), statement


def seam_event_rows(connection):
    columns = [row[1] for row in connection.execute("PRAGMA table_info(spend_events)")]
    scope = [columns.index(name) for name in ("day", "org", "team", "project_primary")]
    return {row[columns.index("id")]: (tuple(row), tuple(row[index] for index in scope))
            for row in connection.execute("SELECT * FROM spend_events")}


def seam_assert_connection_triggers(connection):
    assert not connection.execute("SELECT name FROM sqlite_temp_master WHERE type='trigger' AND tbl_name=?",
                                  ("spend_events",)).fetchall()
    # TEMP triggers do not test SQLITE_DBCONFIG_ENABLE_TRIGGER. Exercise a
    # persistent trigger inside a rolled-back savepoint instead.
    connection.execute("SAVEPOINT seam_trigger_check")
    try:
        connection.execute(f"CREATE TABLE {SEAM_TRIGGER_PROBE_TABLE}(value INTEGER)")
        connection.execute(f"CREATE TRIGGER {SEAM_TRIGGER_PROBE_TRIGGER} AFTER INSERT ON {SEAM_TRIGGER_PROBE_TABLE} "
                           f"BEGIN UPDATE {SEAM_TRIGGER_PROBE_TABLE} SET value=value+1; END")
        connection.execute(f"INSERT INTO {SEAM_TRIGGER_PROBE_TABLE} VALUES (0)")
        assert connection.execute(f"SELECT value FROM {SEAM_TRIGGER_PROBE_TABLE}").fetchone()[0] == 1
    finally:
        connection.execute("ROLLBACK TO seam_trigger_check")
        connection.execute("RELEASE seam_trigger_check")


def seam_exercise_legacy_nano_repair():
    """Drive the legacy helper on an existing event and observe its actual SQL."""
    from spendguard.store.money_ledger import ledger as ledger_module

    with tempfile.TemporaryDirectory(prefix="spendguard-agent-seam-legacy-") as directory:
        path = Path(directory) / SEAM_DATABASE
        writer = ledger.SpendLedger(path, owned_connection=config.open_ledger_connection(path))
        connection = writer._conn
        try:
            writer.record_event({"source": SEAM_SOURCE, "day": SEAM_DAY, "realtime_usd": SEAM_AMOUNT})
            connection.execute(f"UPDATE {capture.ROLLUP_STATE_TABLE} SET open_day=?", (SEAM_OPEN_DAY,))
            connection.execute(f"DELETE FROM {capture.ROLLUP_DIRTY_DAY_TABLE}")
            connection.execute("UPDATE spend_events SET realtime_usd_nano=NULL")
            connection.execute(f"DELETE FROM {capture.ROLLUP_DIRTY_DAY_TABLE}")
            connection.commit()
            traced = []
            connection.set_trace_callback(traced.append)
            with patch.object(ledger_module, "nano_schema_migration_completed", return_value=False), \
                    patch.object(ledger_module, "record_nano_schema_migration_completion"):
                ledger_module._initialize_spend_event_nano_schema(connection)
            connection.set_trace_callback(None)
            assert any(statement.upper().startswith("UPDATE SPEND_EVENTS SET REALTIME_USD_NANO=")
                       for statement in traced), traced
            seam_assert_plain_event_writes(traced)
            expected = next(iter(seam_event_rows(connection).values()))[1][0]
            assert expected in {row[0] for row in connection.execute(
                f"SELECT day FROM {capture.ROLLUP_DIRTY_DAY_TABLE}")}
        finally:
            connection.close()


def seam_exercise_ownership_rewrite():
    from spendguard.analyze.reconciliation import reconcile_gap_ownership as ownership

    with tempfile.TemporaryDirectory(prefix="spendguard-agent-seam-ownership-") as directory:
        path = Path(directory) / SEAM_DATABASE
        writer = ledger.SpendLedger(path, owned_connection=config.open_ledger_connection(path))
        connection = writer._conn
        try:
            writer.record_event({"source": SEAM_SOURCE, "day": SEAM_DAY,
                                 "recon_marker": ownership.budget._RECONCILED,
                                 "invoice_id": f"{SEAM_SOURCE}:{SEAM_PERIOD}", "realtime_usd": SEAM_AMOUNT})
            connection.execute(f"UPDATE {capture.ROLLUP_STATE_TABLE} SET open_day=?", (SEAM_OPEN_DAY,))
            connection.execute(f"DELETE FROM {capture.ROLLUP_DIRTY_DAY_TABLE}")
            connection.commit()
            traced = []
            connection.set_trace_callback(traced.append)
            with patch.object(ownership, "current_ledger_writer_connection", return_value=connection), \
                    patch.object(ownership.budget, "resolve_snapshot_once"), \
                    patch.object(ownership, "commit_reconcile_gap_ownership_plan",
                                 ownership.commit_reconcile_gap_ownership_plan.__wrapped__):
                result = ownership.apply_reconcile_gap_provider_ownership(writer, None)
            connection.set_trace_callback(None)
            assert result["backfilled"] == 1, result
            assert any(statement.upper().startswith("UPDATE SPEND_EVENTS SET PROVIDER=")
                       for statement in traced), traced
            seam_assert_plain_event_writes(traced)
            expected = next(iter(seam_event_rows(connection).values()))[1][0]
            assert expected in {row[0] for row in connection.execute(
                f"SELECT day FROM {capture.ROLLUP_DIRTY_DAY_TABLE}")}
        finally:
            connection.close()


def seam_exercise_dirty_day_probe():
    probe_path = Path(__file__).resolve().parents[1] / "scripts" / "probe" / "ledger_dirty_day_work_probe.py"
    probe_spec = importlib.util.spec_from_file_location("seam_dirty_day_probe", probe_path)
    probe = importlib.util.module_from_spec(probe_spec)
    probe_spec.loader.exec_module(probe)

    traces = []
    original_init = ledger.SpendLedger.__init__

    def seam_trace_probe_ledger(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self._conn.set_trace_callback(traces.append)

    with patch.dict(os.environ), patch.object(ledger.SpendLedger, "__init__", seam_trace_probe_ledger):
        probe.run_dirty_day_work_probe(row_count=3, closed_days=2, dirty_days=1,
                                       deadline_seconds=probe.PROBE_DEADLINE_SECONDS)
    for verb in ("INSERT", "UPDATE", "DELETE"):
        assert any(statement.upper().startswith(f"{verb} ") and "SPEND_EVENTS" in statement.upper()
                   for statement in traces), (verb, traces)
    seam_assert_plain_event_writes(traces)


def seam_exercise_cutover_rewrite():
    from spendguard import budget
    from spendguard.store.money_ledger import ledger_writer, migrate_charges

    with tempfile.TemporaryDirectory(prefix="spendguard-agent-seam-cutover-") as directory:
        path = Path(directory) / SEAM_DATABASE
        writer = ledger.SpendLedger(path, owned_connection=config.open_ledger_connection(path))
        writer.record_event({"source": SEAM_SOURCE, "day": SEAM_DAY, "realtime_usd": SEAM_AMOUNT})
        writer._conn.execute("CREATE TABLE charges(ts,day,provider,model,kind,cost,project,conv_id,key_fp)")
        writer._conn.execute("INSERT INTO charges VALUES (?,?,?,?,?,?,?,?,?)",
                             (SEAM_DAY, SEAM_DAY, SEAM_SOURCE, SEAM_SOURCE, "realtime", 1, "", "", ""))
        writer._conn.commit()
        writer._conn.close()
        traces = []
        original_current = ledger_writer.current_ledger_writer_connection

        def seam_trace_cutover_connection(*args, **kwargs):
            connection = original_current(*args, **kwargs)
            if connection is not None:
                connection.set_trace_callback(traces.append)
            return connection

        with patch.object(budget, "snapshot", return_value=None), \
                patch.object(ledger_writer, "current_ledger_writer_connection", seam_trace_cutover_connection):
            result = migrate_charges.run_cutover(db_path=path)
        assert result["migrated"] == 1, result
        assert any(statement.upper().startswith("ALTER TABLE SPEND_EVENTS RENAME") for statement in traces), traces
        assert any(statement.upper().startswith("INSERT INTO SPEND_EVENTS ") for statement in traces), traces
        seam_assert_plain_event_writes(traces)
        connection = config.open_ledger_connection(path)
        try:
            names = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='spend_events'")}
            assert set(SEAM_CAPTURE_TRIGGER.values()) <= names, names
            connection.execute(f"UPDATE {capture.ROLLUP_STATE_TABLE} SET open_day=?", (SEAM_OPEN_DAY,))
            connection.execute(f"DELETE FROM {capture.ROLLUP_DIRTY_DAY_TABLE}")
            connection.execute("INSERT INTO spend_events(id,day) VALUES (?,?)", (SEAM_INSERT_ID, SEAM_DAY))
            assert connection.execute(f"SELECT 1 FROM {capture.ROLLUP_DIRTY_DAY_TABLE} WHERE day=?",
                                      (SEAM_DAY,)).fetchone()
        finally:
            connection.close()


def seam_exercise_writer(case, suppress_capture=False):
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-writer-seam-") as directory:
        path = Path(directory) / SEAM_DATABASE
        writer = ledger.SpendLedger(path, owned_connection=config.open_ledger_connection(path))
        connection = writer._conn
        try:
            identifier = writer.record_event({"source": SEAM_SOURCE, "day": SEAM_DAY,
                                              "period": SEAM_PERIOD, "realtime_usd": SEAM_AMOUNT})
            connection.execute(f"UPDATE {capture.ROLLUP_STATE_TABLE} SET open_day=?", (SEAM_OPEN_DAY,))
            connection.execute(f"DELETE FROM {capture.ROLLUP_DIRTY_DAY_TABLE}")
            connection.commit()
            if suppress_capture:
                connection.execute(f"DROP TRIGGER {SEAM_CAPTURE_TRIGGER[case]}")
                connection.commit()
            before = seam_event_rows(connection)
            traced = []
            connection.set_trace_callback(traced.append)
            if case == "record":
                writer.record_event({"id": SEAM_INSERT_ID, "source": SEAM_SOURCE, "day": SEAM_DAY, "period": SEAM_PERIOD,
                                     "realtime_usd": SEAM_CHANGED_AMOUNT})
            elif case == "update":
                writer.update(identifier, {"realtime_usd": SEAM_CHANGED_AMOUNT})
            elif case == "retag":
                writer.bulk_retag_project(SEAM_PROJECT)
            elif case == "lock":
                writer.lock_period(SEAM_PERIOD)
            elif case == "delete":
                writer.delete(where={"id": identifier})
            elif case == "backfill unchanged":
                writer._backfill_spend_event_nano_columns()
                connection.commit()
            elif case == "benchmark":
                _populate_ledger_performance_fixture(writer, SEAM_BENCHMARK_PROFILE)
            connection.set_trace_callback(None)
            after = seam_event_rows(connection)
            changed = set()
            for key in before.keys() | after.keys():
                if before.get(key) != after.get(key):
                    for rows in (before, after):
                        if key in rows:
                            changed.add(rows[key][1][0])
            captured = {row[0] for row in connection.execute(
                f"SELECT day FROM {capture.ROLLUP_DIRTY_DAY_TABLE}")}
            expected_verb = {"record": "INSERT", "update": "UPDATE", "retag": "UPDATE",
                             "lock": "UPDATE", "delete": "DELETE", "backfill unchanged": "UPDATE",
                             "benchmark": "INSERT"}[case]
            assert any(statement.lstrip().upper().startswith(expected_verb) and
                       "SPEND_EVENTS" in statement.upper() for statement in traced), (case, traced)
            seam_assert_plain_event_writes(traced)
            if case == "backfill unchanged":
                assert not changed, (case, changed, captured)
                print(f"[INFO] unchanged backfill over-capture: {len(captured)} pair(s)")
                seam_assert_connection_triggers(connection)
                return
            assert changed, case
            if suppress_capture:
                assert captured != changed, (case, changed, captured)
            else:
                assert changed <= captured, (case, changed, captured)
            seam_assert_connection_triggers(connection)
        finally:
            connection.close()


def check_ledger_writer_capture_seams():
    for case in ("record", "update", "retag", "lock", "delete"):
        seam_exercise_writer(case)
        seam_exercise_writer(case, suppress_capture=True)
        print(f"[OK] traced writer: {case}")
    seam_exercise_writer("backfill unchanged")
    print("[OK] traced writer: unchanged backfill")
    seam_exercise_writer("benchmark")
    print("[OK] traced writer: benchmark")
    seam_exercise_legacy_nano_repair()
    print("[OK] traced writer: legacy nano repair")
    seam_exercise_ownership_rewrite()
    print("[OK] traced writer: ownership rewrite")
    seam_exercise_dirty_day_probe()
    print("[OK] traced writer: dirty-day probe")
    seam_exercise_cutover_rewrite()
    print("[OK] traced writer: charges cutover")
    print(f"[INFO] drove 11 of {11 + len(SEAM_UNREVIEWED)} identified writer paths")
    for writer in SEAM_UNREVIEWED:
        print(f"[UNREVIEWED] {writer}: no execution harness in this test")


if __name__ == "__main__":
    check_ledger_writer_capture_seams()
