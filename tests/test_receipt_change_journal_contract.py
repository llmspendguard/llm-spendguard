"""Receipt projection changes survive maintenance until its frontier advances."""
import sqlite3

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-change-journal-")

from spendguard.store.money_ledger import ledger_rollup_capture as capture  # noqa: E402

DAY_ONE = "2026-01-01"
DAY_TWO = "2026-01-02"
PROJECT = "receipt-change-fixture"
BATCH_SIZE = 2


def test_receipt_change_journal_survives_retirement_and_records_corrections():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE spend_events (id TEXT PRIMARY KEY, day TEXT, org TEXT, team TEXT, project_primary TEXT)")
    capture.activate_receipt_change_tracking(db)
    db.commit()
    db.execute("INSERT INTO spend_events VALUES (?,?,NULL,NULL,?)", (PROJECT, DAY_ONE, PROJECT))
    db.execute("UPDATE spend_events SET day=? WHERE project_primary=?", (DAY_TWO, PROJECT))
    db.execute("DELETE FROM spend_events WHERE project_primary=?", (PROJECT,))
    db.commit()
    assert capture.drain_retired_rollup_journal_batch(db) == 0
    changes = db.execute("SELECT day FROM rollup_event_change ORDER BY sequence").fetchall()
    assert changes == [(DAY_ONE,), (DAY_ONE,), (DAY_TWO,), (DAY_TWO,)]
    assert capture.receipt_change_frontier(db) == 0
    db.close()


def test_receipt_change_batches_resume_only_after_committed_frontier():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE spend_events (id TEXT PRIMARY KEY, day TEXT, org TEXT, team TEXT, project_primary TEXT)")
    capture.activate_receipt_change_tracking(db)
    db.commit()
    db.execute("INSERT INTO spend_events VALUES (?,?,NULL,NULL,?)", (PROJECT, DAY_ONE, PROJECT))
    db.execute("UPDATE spend_events SET day=? WHERE project_primary=?", (DAY_TWO, PROJECT))
    db.commit()
    first = capture.read_receipt_change_batch(db, batch_rows=BATCH_SIZE)
    assert len(first) == BATCH_SIZE
    assert capture.read_receipt_change_batch(db, batch_rows=BATCH_SIZE) == first
    capture.advance_receipt_change_frontier(db, first[-1][0])
    db.rollback()
    assert capture.read_receipt_change_batch(db, batch_rows=BATCH_SIZE) == first
    capture.advance_receipt_change_frontier(db, first[-1][0])
    db.commit()
    remaining = capture.read_receipt_change_batch(db, batch_rows=BATCH_SIZE)
    assert [row[1] for row in remaining] == [DAY_TWO]
    db.close()


def test_receipt_change_batch_contains_old_and_new_event_identity():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE spend_events (id TEXT PRIMARY KEY, day TEXT, org TEXT, team TEXT, project_primary TEXT)")
    capture.activate_receipt_change_tracking(db)
    db.commit()
    db.execute("INSERT INTO spend_events VALUES (?,?,NULL,NULL,?)", (PROJECT, DAY_ONE, PROJECT))
    db.execute("UPDATE spend_events SET id=? WHERE id=?", (DAY_TWO, PROJECT))
    db.execute("DELETE FROM spend_events WHERE id=?", (DAY_TWO,))
    db.commit()
    changes = capture.read_receipt_event_identity_batch(db, batch_rows=BATCH_SIZE * BATCH_SIZE)
    assert [row[1] for row in changes] == [PROJECT, PROJECT, DAY_TWO, DAY_TWO]
    capture.advance_receipt_identity_frontier(db, changes[-1][0])
    db.rollback()
    assert capture.read_receipt_event_identity_batch(db, batch_rows=BATCH_SIZE * BATCH_SIZE) == changes
    capture.advance_receipt_identity_frontier(db, changes[-1][0])
    db.commit()
    assert capture.read_receipt_event_identity_batch(db, batch_rows=BATCH_SIZE) == []
    db.execute("INSERT OR REPLACE INTO spend_events VALUES (?,?,NULL,NULL,?)", (PROJECT, DAY_ONE, PROJECT))
    db.execute("INSERT OR REPLACE INTO spend_events VALUES (?,?,NULL,NULL,?)", (PROJECT, DAY_TWO, PROJECT))
    db.commit()
    assert [row[1] for row in capture.read_receipt_event_identity_batch(db, batch_rows=BATCH_SIZE)] == [PROJECT, PROJECT]
    db.close()


def test_receipt_identity_capture_rejects_changed_schema():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE spend_events (id TEXT PRIMARY KEY, day TEXT, org TEXT, team TEXT, project_primary TEXT)")
    capture.activate_receipt_change_tracking(db)
    db.execute("DROP TRIGGER receipt_identity_capture_update")
    try:
        capture.read_receipt_event_identity_batch(db)
    except sqlite3.IntegrityError:
        pass
    else:
        raise AssertionError("changed capture schema must invalidate the receipt identity journal")
    db.close()


def test_receipt_identity_capture_records_rowid_replacement_victim():
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE spend_events (id TEXT PRIMARY KEY, day TEXT, org TEXT, team TEXT, project_primary TEXT)')
    db.execute('INSERT INTO spend_events(rowid,id,day) VALUES (?,?,?)', (BATCH_SIZE, PROJECT, DAY_ONE))
    capture.activate_receipt_change_tracking(db)
    db.commit()
    db.execute('INSERT OR REPLACE INTO spend_events(rowid,id,day) VALUES (?,?,?)', (BATCH_SIZE, DAY_TWO, DAY_TWO))
    db.commit()
    changes = capture.read_receipt_event_identity_batch(db)
    assert [row[1] for row in changes] == [PROJECT, DAY_TWO]
    db.close()


def test_receipt_identity_capture_records_rowid_update_replacement_victim():
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE spend_events (id TEXT PRIMARY KEY, day TEXT, org TEXT, team TEXT, project_primary TEXT)')
    db.executemany('INSERT INTO spend_events(rowid,id,day) VALUES (?,?,?)',
                   [(BATCH_SIZE, PROJECT, DAY_ONE), (BATCH_SIZE + 1, DAY_TWO, DAY_TWO)])
    capture.activate_receipt_change_tracking(db)
    db.commit()
    db.execute('UPDATE OR REPLACE spend_events SET rowid=? WHERE id=?', (BATCH_SIZE, DAY_TWO))
    db.commit()
    changes = capture.read_receipt_event_identity_batch(db)
    assert [row[1] for row in changes] == [PROJECT, DAY_TWO, DAY_TWO]
    db.close()


if __name__ == "__main__":
    test_receipt_change_journal_survives_retirement_and_records_corrections()
    test_receipt_change_batches_resume_only_after_committed_frontier()
    test_receipt_change_batch_contains_old_and_new_event_identity()
    test_receipt_identity_capture_rejects_changed_schema()
    test_receipt_identity_capture_records_rowid_replacement_victim()
    test_receipt_identity_capture_records_rowid_update_replacement_victim()
