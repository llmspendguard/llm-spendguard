"""Measure a budget read against a synthetic ledger.

Set HOME and SPENDGUARD_HOME to a disposable directory before starting Python:
the interpreter's startup hook runs before this script can isolate itself.
"""
import argparse
import contextlib
import datetime
import json
import os
import pathlib
import tempfile
import time
from unittest.mock import patch
from zoneinfo import ZoneInfo

PROBE_CLOSED_DAYS = 4
PROBE_EVENT_AMOUNT = "0.01"
PROBE_SOURCE = "dirty-day-work-probe"
PROBE_DATABASE = "ledger-probe.sqlite"
PROBE_DEADLINE_SECONDS = 300
PROBE_WRITE_OPERATIONS = frozenset(("INSERT", "UPDATE", "DELETE", "REPLACE"))


def run_dirty_day_work_probe(row_count, closed_days, dirty_days, deadline_seconds):
    """Create N synthetic rows, publish, dirty K days, and measure one budget read."""
    if not 1 <= dirty_days <= closed_days or row_count < closed_days + 1:
        raise ValueError("require 1 <= dirty days <= closed days and at least one row per day")
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-rollup-probe-") as home:
        os.environ["SPENDGUARD_HOME"] = home
        from spendguard import budget, config, ledger
        from spendguard.store.money_ledger import ledger_wal_maintenance
        from spendguard.store.spend_search import ledger_read_accessors

        path = pathlib.Path(home) / PROBE_DATABASE
        writer = ledger.SpendLedger(path, owned_connection=config.open_ledger_connection(path))
        today = datetime.datetime.now(datetime.timezone.utc).astimezone(
            ZoneInfo(config.spend_daily_rollup_reporting_timezone())).date()
        days = tuple((today - datetime.timedelta(days=offset)).isoformat()
                     for offset in range(closed_days + 1))
        seed = writer.record_event({"source": PROBE_SOURCE, "day": days[-1],
                                    "realtime_usd": PROBE_EVENT_AMOUNT})
        template = dict(writer._conn.execute("SELECT * FROM spend_events WHERE id=?", (seed,)).fetchone())
        columns = tuple(row[1] for row in writer._conn.execute('PRAGMA table_info(spend_events)'))
        insert = ("INSERT INTO spend_events (" + ",".join(columns) + ") VALUES ("
                  + ",".join("?" for _ in columns) + ")")
        writer._conn.execute("DELETE FROM spend_events")

        def synthetic_probe_events():
            for index in range(row_count):
                row = dict(template)
                row.update(id=str(index), day=days[index % len(days)], conv_id=str(index), chain=str(index))
                yield tuple(row[column] for column in columns)

        writer._conn.executemany(insert, synthetic_probe_events())
        writer._conn.commit()
        with patch.object(config, "db_path", return_value=path), \
                patch.object(budget._LEDGER_TL, "led", writer, create=True):
            try:
                budget.spent_all_time(deadline_s=deadline_seconds)
                for index in range(1, dirty_days + 1):
                    writer._conn.execute("UPDATE spend_events SET conv_id=conv_id WHERE id=?", (str(index),))
                writer._conn.commit()
                dirty = tuple(row[0] for row in writer._conn.execute(
                    "SELECT day FROM rollup_dirty_day ORDER BY day"))
                if len(dirty) != dirty_days:
                    raise AssertionError((dirty, dirty_days))
                placeholders = ",".join("?" for _ in dirty)
                dirty_rows = writer._conn.execute(
                    f"SELECT COUNT(*) FROM spend_events WHERE day IN ({placeholders})", dirty).fetchone()[0]
                traces = []
                checkpoints = []
                original_reader = ledger_read_accessors.resolve__ledger_read_connection
                original_maintenance = config.open_ledger_maintenance_connection

                @contextlib.contextmanager
                def instrument_probe_reader(*args, **kwargs):
                    with original_reader(*args, **kwargs) as connection:
                        connection.set_trace_callback(traces.append)
                        try:
                            yield connection
                        finally:
                            connection.set_trace_callback(None)

                def instrument_probe_maintenance(*args, **kwargs):
                    connection = original_maintenance(*args, **kwargs)
                    connection.set_trace_callback(traces.append)
                    return connection

                original_checkpoint = ledger_wal_maintenance.truncate_ledger_wal_bounded

                def instrument_probe_checkpoint(*args, **kwargs):
                    report = original_checkpoint(*args, **kwargs)
                    checkpoints.append(report.status)
                    return report

                observer = getattr(budget._LEDGER_TL, "projection_observer", None)
                if observer is not None:
                    observer[2].set_trace_callback(traces.append)
                with patch.object(ledger_read_accessors, "resolve__ledger_read_connection", instrument_probe_reader), \
                        patch.object(config, "open_ledger_maintenance_connection", instrument_probe_maintenance), \
                        patch.object(ledger_wal_maintenance, "truncate_ledger_wal_bounded", instrument_probe_checkpoint):
                    started = time.perf_counter()
                    result = budget.spent_all_time(deadline_s=deadline_seconds)
                    elapsed = time.perf_counter() - started
                operations = [statement.lstrip().split(None, 1)[0].upper() for statement in traces if statement.strip()]
                print(json.dumps({"rows": row_count, "closed_days": closed_days, "dirty_days": len(dirty),
                                  "rows_in_dirty_days": dirty_rows, "latency_seconds": elapsed,
                                  "result_usd": result, "trace_callbacks": len(traces),
                                  "write_trace_callbacks": sum(op in PROBE_WRITE_OPERATIONS for op in operations),
                                  "checkpoint_attempts": len(checkpoints), "checkpoint_outcomes": checkpoints,
                                  "rows_scanned": None,
                                  "trace_note": "Traces exclude connection-open SQL and include trigger repetitions; "
                                                "rows scanned unavailable"}))
            finally:
                observer = getattr(budget._LEDGER_TL, "projection_observer", None)
                if observer is not None:
                    observer[1].__exit__(None, None, None)
                    del budget._LEDGER_TL.projection_observer
                writer._conn.close()
                home_bytes = sum(item.stat().st_size for item in pathlib.Path(home).rglob("*") if item.is_file())
                print(json.dumps({"temporary_homes_removed": 1, "bytes_before_removal": home_bytes}))


def parse_dirty_day_probe_arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, required=True)
    parser.add_argument("--closed-days", type=int, default=PROBE_CLOSED_DAYS)
    parser.add_argument("--dirty-days", type=int, required=True)
    parser.add_argument("--deadline-seconds", type=float, default=PROBE_DEADLINE_SECONDS)
    return parser.parse_args()


if __name__ == "__main__":
    arguments = parse_dirty_day_probe_arguments()
    run_dirty_day_work_probe(arguments.rows, arguments.closed_days, arguments.dirty_days, arguments.deadline_seconds)
