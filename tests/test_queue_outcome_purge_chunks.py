"""Outcome retention deletes bounded chunks using the collection timestamp index."""
import contextlib
import os

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-outcome-chunks-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")

from spendguard import lane_queue  # noqa: E402
from spendguard.manage.token_operations import lane_queue_collection  # noqa: E402

OUTCOME_PURGE_TEST_ROWS = 5
OUTCOME_PURGE_TEST_CHUNK = 2
OUTCOME_PURGE_OLD_TIMESTAMP = "2000-01-01T00:00:00Z"
OUTCOME_PURGE_CUTOFF = "2001-01-01T00:00:00Z"


def prove_outcome_purge_uses_bounded_indexed_transactions():
    with lane_queue._queue_op() as connection:
        indices = {row[1] for row in connection.execute("PRAGMA index_list(lane_queue_outcome)")}
        assert "lane_queue_outcome_collected" in indices, indices
        connection.executemany("INSERT INTO lane_queue_outcome(id,collect_ts) VALUES (?,?)",
                               [(index, OUTCOME_PURGE_OLD_TIMESTAMP) for index in range(1, OUTCOME_PURGE_TEST_ROWS + 1)])
        connection.commit()
    original = lane_queue._queue_op
    deletes = []

    class PurgeConnectionRecorder:
        def __init__(self, connection):
            self.connection = connection

        def execute(self, sql, parameters=()):
            cursor = self.connection.execute(sql, parameters)
            if sql.lstrip().upper().startswith("DELETE"):
                deletes.append(cursor.rowcount)
            return cursor

        def commit(self):
            self.connection.commit()

    @contextlib.contextmanager
    def recorded_queue_transaction():
        with original() as connection:
            yield PurgeConnectionRecorder(connection)

    lane_queue._queue_op = recorded_queue_transaction
    try:
        lane_queue_collection.purge_queue_collection_outcomes(lane_queue, OUTCOME_PURGE_CUTOFF, OUTCOME_PURGE_TEST_CHUNK)
    finally:
        lane_queue._queue_op = original
    assert sum(deletes) == OUTCOME_PURGE_TEST_ROWS, deletes
    assert len(deletes) > 1 and max(deletes) <= OUTCOME_PURGE_TEST_CHUNK, deletes


if __name__ == "__main__":
    prove_outcome_purge_uses_bounded_indexed_transactions()
    print("OK outcome purge indexed and chunked")
