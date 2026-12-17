"""A resumable event projection handles corrections without losing its old image."""
import sqlite3

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-event-image-")

from spendguard.store.money_ledger import ledger_rollup_capture as capture  # noqa: E402
from spendguard.store.money_ledger import receipt_event_image_projection as projection  # noqa: E402
from spendguard.store.money_ledger import receipt_basis_projection as basis  # noqa: E402

BATCH_ROWS = 1


def _apply_fixture_event_delta(db, old, new):
    for sign, image in ((-1, old), (1, new)):
        if image is not None:
            db.execute("INSERT INTO totals VALUES (?, ?) ON CONFLICT(scope) DO UPDATE "
                       "SET amount=amount+excluded.amount", (image['scope'], sign * image['amount']))


def test_receipt_event_images_resume_and_reconcile_corrections():
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE spend_events (id TEXT PRIMARY KEY, day TEXT, org TEXT, team TEXT, '
               'project_primary TEXT, scope TEXT, amount INTEGER)')
    db.execute('CREATE TABLE totals (scope TEXT PRIMARY KEY, amount INTEGER NOT NULL)')
    db.executemany('INSERT INTO spend_events VALUES (?, ?, NULL, NULL, NULL, ?, ?)',
                   [('first', '2026-01-01', 'a', 3), ('second', '2026-01-01', 'a', 5)])
    projection.initialize_receipt_event_image_store(db, ('scope', 'amount'))
    capture.activate_receipt_change_tracking(db)
    db.commit()
    assert not projection.bootstrap_receipt_event_images(db, _apply_fixture_event_delta, batch_rows=BATCH_ROWS)
    db.commit()
    db.execute("UPDATE spend_events SET scope='b', amount=7 WHERE id='first'")
    db.execute("DELETE FROM spend_events WHERE id='second'")
    db.commit()
    while not projection.bootstrap_receipt_event_images(db, _apply_fixture_event_delta, batch_rows=BATCH_ROWS):
        db.commit()
    db.commit()
    assert projection.replay_receipt_event_images(db, _apply_fixture_event_delta, batch_rows=BATCH_ROWS)
    db.rollback()
    while projection.replay_receipt_event_images(db, _apply_fixture_event_delta, batch_rows=BATCH_ROWS):
        db.commit()
    assert dict(db.execute('SELECT scope, amount FROM totals')) == {'a': 0, 'b': 7}
    db.execute("INSERT OR REPLACE INTO spend_events VALUES ('first', '2026-01-01', NULL, NULL, NULL, 'b', 11)")
    db.commit()
    while projection.replay_receipt_event_images(db, _apply_fixture_event_delta, batch_rows=BATCH_ROWS):
        db.commit()
    assert dict(db.execute('SELECT scope, amount FROM totals')) == {'a': 0, 'b': 11}
    db.close()


def test_receipt_basis_projection_moves_prior_amount_between_groups():
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE receipt_basis_totals (day TEXT, basis TEXT, nanos INTEGER, n INTEGER, '
               'PRIMARY KEY(day,basis))')
    old = dict(day='2026-01-01', cost_basis='metered', is_meta=0, reconciled=0, status='',
               batch_usd_nano=3, realtime_usd_nano=5, est_chat_usd_nano=7,
               remote_compute_usd_nano=0, subscription_usd_nano=0, external_usd_nano=0)
    basis.apply_receipt_basis_delta(db, None, old)
    changed = dict(old, cost_basis='estimated', batch_usd_nano=13)
    basis.apply_receipt_basis_delta(db, old, changed)
    assert db.execute('SELECT basis,nanos,n FROM receipt_basis_totals').fetchall() == [('estimated', 25, 1)]
    basis.apply_receipt_basis_delta(db, changed, dict(changed, status='void'))
    assert db.execute('SELECT * FROM receipt_basis_totals').fetchall() == []
    db.close()


def test_receipt_basis_projection_matches_grouped_ledger_after_replay():
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE spend_events (id TEXT PRIMARY KEY, day TEXT, org TEXT, team TEXT, '
               'project_primary TEXT, cost_basis TEXT, is_meta INTEGER, reconciled INTEGER, status TEXT, '
               'batch_usd_nano INTEGER, realtime_usd_nano INTEGER, est_chat_usd_nano INTEGER, '
               'remote_compute_usd_nano INTEGER, subscription_usd_nano INTEGER, external_usd_nano INTEGER)')
    db.executemany('INSERT INTO spend_events VALUES (?,?,NULL,NULL,NULL,?,0,0,?,?,?,?,?,?,?)', [
        ('one', '2026-01-01', 'billed', '', 1, 2, 3, 4, 5, 6),
        ('two', '2026-01-02', 'unpriced', '', 2, 3, 4, 5, 6, 7),
        ('three', '2026-01-02', 'billed', 'void', 3, 4, 5, 6, 7, 8),
    ])
    basis.initialize_receipt_basis_totals(db)
    projection.initialize_receipt_event_image_store(db, basis.RECEIPT_BASIS_IMAGE_COLUMNS)
    capture.activate_receipt_change_tracking(db)
    db.commit()
    assert not projection.bootstrap_receipt_event_images(db, basis.apply_receipt_basis_delta, batch_rows=BATCH_ROWS)
    db.execute("UPDATE spend_events SET cost_basis='estimated', batch_usd_nano=11 WHERE id='one'")
    db.execute("UPDATE spend_events SET cost_basis='billed' WHERE id='two'")
    db.commit()
    while not projection.bootstrap_receipt_event_images(db, basis.apply_receipt_basis_delta, batch_rows=BATCH_ROWS):
        db.commit()
    db.commit()
    while projection.replay_receipt_event_images(db, basis.apply_receipt_basis_delta, batch_rows=BATCH_ROWS):
        db.commit()
    expected = db.execute("SELECT day,cost_basis,"
                          "SUM(batch_usd_nano)+SUM(realtime_usd_nano)+SUM(est_chat_usd_nano)+"
                          "SUM(remote_compute_usd_nano)+SUM(subscription_usd_nano)+SUM(external_usd_nano),"
                          "COUNT(*) FROM spend_events WHERE is_meta=0 AND reconciled=0 "
                          "AND COALESCE(status,'') NOT IN ('void','reversed') "
                          "AND COALESCE(cost_basis,'') != 'unpriced' GROUP BY day,cost_basis ORDER BY day,cost_basis")
    actual = db.execute('SELECT day,basis,nanos,n FROM receipt_basis_totals ORDER BY day,basis').fetchall()
    assert actual == expected.fetchall()
    db.close()


def test_receipt_image_bootstrap_rejects_untracked_replace_conflicts():
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE spend_events (id TEXT PRIMARY KEY, external_key TEXT UNIQUE)')
    try:
        projection.initialize_receipt_event_image_store(db, ('external_key',))
    except sqlite3.IntegrityError:
        pass
    else:
        raise AssertionError('an alternate unique key can replace an unjournaled identity')
    db.close()


if __name__ == '__main__':
    test_receipt_event_images_resume_and_reconcile_corrections()
    test_receipt_basis_projection_moves_prior_amount_between_groups()
    test_receipt_basis_projection_matches_grouped_ledger_after_replay()
    test_receipt_image_bootstrap_rejects_untracked_replace_conflicts()
