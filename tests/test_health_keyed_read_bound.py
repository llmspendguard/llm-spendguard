"""Recorded health lookups read only the requested resources."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-health-keyed-read-")

from unittest.mock import patch

RETAINED_MODEL_COUNT = 300
TARGET_LANE = "test-health-target-lane"


def test_health_keyed_read_limits_retained_rows():
    import datetime
    import sqlite3
    import tempfile
    from pathlib import Path
    from spendguard.analyze.measurement import reliability
    from spendguard.store import configuration

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "health.sqlite"
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE lane_health (resource TEXT PRIMARY KEY, kind TEXT, reachable INTEGER, "
                       "reason TEXT, fix TEXT, command TEXT, source TEXT, ts TEXT, failure_kind TEXT)")
            rows = [(f"model-{index}", "model", 0, None, None, None, "test", now, None)
                    for index in range(RETAINED_MODEL_COUNT)]
            rows.append((TARGET_LANE, "lane", 0, None, None, None, "test", now, None))
            db.executemany("INSERT INTO lane_health VALUES (?,?,?,?,?,?,?,?,?)", rows)

        original_open = configuration.open_ledger_connection
        fetched = []

        class CountedConnection:
            def __init__(self, connection):
                self.connection = connection

            def execute(self, query, parameters=()):
                cursor = self.connection.execute(query, parameters)
                if "FROM lane_health" not in query:
                    return cursor
                class CountedCursor:
                    def fetchall(self):
                        result = cursor.fetchall()
                        fetched.append(len(result))
                        return result
                return CountedCursor()

            def close(self):
                self.connection.close()

        def open_counted_connection(*args, **kwargs):
            return CountedConnection(original_open(*args, **kwargs))

        with (patch.object(configuration, "db_path", return_value=path),
              patch.object(configuration, "open_ledger_connection", side_effect=open_counted_connection)):
            result = reliability.health_reds(read_only=True, resources=[("lane", TARGET_LANE)])
        assert [row["resource"] for row in result] == [TARGET_LANE]
        assert sum(fetched) == 1, fetched


def test_malformed_probe_does_not_supersede_health_failure():
    import datetime
    from types import SimpleNamespace
    from spendguard.analyze.measurement import health_read_only

    now = datetime.datetime.now(datetime.timezone.utc)
    earlier = now - datetime.timedelta(hours=1)
    accessors = SimpleNamespace(resolve__last_probe_ok=lambda *args, **kwargs: ("false", now.isoformat()))
    result = health_read_only._health_red_is_superseded(
        TARGET_LANE, "lane", "sweep", earlier.isoformat(), True, None, accessors)
    assert result is None, result


if __name__ == "__main__":
    test_malformed_probe_does_not_supersede_health_failure()
    test_health_keyed_read_limits_retained_rows()
