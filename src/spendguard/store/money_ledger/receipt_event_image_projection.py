"""Bounded, transactional event images for correction-aware receipt projections.

Initialize before enabling capture. The caller applies each delta on the same
connection and commits the image, aggregate and frontier together.
"""
import json
import sqlite3

from .ledger_rollup_capture import advance_receipt_identity_frontier, read_receipt_event_identity_batch

RECEIPT_IMAGE_BATCH_ROWS = 256


def initialize_receipt_event_image_store(connection, columns):
    """Create the image store before activating the identity journal."""
    columns = tuple(columns)
    available = {row[1] for row in connection.execute('PRAGMA table_info(spend_events)')}
    if not columns or len(set(columns)) != len(columns) or 'id' in columns or not set(columns) <= available:
        raise ValueError('invalid receipt image columns')
    for index in connection.execute('PRAGMA index_list(spend_events)').fetchall():
        if index[2]:
            name = '"' + index[1].replace('"', '""') + '"'
            indexed = [row[2] for row in connection.execute(f'PRAGMA index_info({name})')]
            if indexed != ['id']:
                raise sqlite3.IntegrityError('receipt capture cannot track replacement through alternate unique keys')
    connection.execute('CREATE TABLE IF NOT EXISTS receipt_snapshot_event_images '
                       '(event_id TEXT PRIMARY KEY, image TEXT NOT NULL)')
    connection.execute('CREATE TABLE IF NOT EXISTS receipt_snapshot_bootstrap_state '
                       '(singleton INTEGER PRIMARY KEY CHECK(singleton=1), columns_json TEXT NOT NULL, '
                       'last_rowid INTEGER, complete INTEGER NOT NULL)')
    encoded = json.dumps(columns, separators=(',', ':'))
    connection.execute('INSERT OR IGNORE INTO receipt_snapshot_bootstrap_state VALUES (1, ?, NULL, 0)', (encoded,))
    stored = connection.execute('SELECT columns_json FROM receipt_snapshot_bootstrap_state WHERE singleton=1').fetchone()
    if stored[0] != encoded:
        raise sqlite3.IntegrityError('receipt image columns changed; rebuild required')


def _receipt_image_columns(connection):
    row = connection.execute('SELECT columns_json, last_rowid, complete '
                             'FROM receipt_snapshot_bootstrap_state WHERE singleton=1').fetchone()
    if row is None:
        raise sqlite3.IntegrityError('receipt image store is not initialized')
    return json.loads(row[0]), row[1], bool(row[2])


def _receipt_quoted_columns(columns):
    return ', '.join('"' + column.replace('"', '""') + '"' for column in columns)


def _update_receipt_event_image(connection, event_id, image, apply_delta):
    if event_id is None:
        raise sqlite3.IntegrityError('receipt projection cannot identify an event without an id')
    row = connection.execute('SELECT image FROM receipt_snapshot_event_images WHERE event_id=?', (event_id,)).fetchone()
    old = json.loads(row[0]) if row else None
    if old == image:
        return
    apply_delta(connection, old, image)
    if image is None:
        connection.execute('DELETE FROM receipt_snapshot_event_images WHERE event_id=?', (event_id,))
    else:
        encoded = json.dumps(image, separators=(',', ':'), allow_nan=False)
        connection.execute('INSERT INTO receipt_snapshot_event_images VALUES (?, ?) '
                           'ON CONFLICT(event_id) DO UPDATE SET image=excluded.image', (event_id, encoded))


def bootstrap_receipt_event_images(connection, apply_delta, *, batch_rows=RECEIPT_IMAGE_BATCH_ROWS):
    """Process at most batch_rows; commit with the caller's aggregate changes."""
    if batch_rows <= 0:
        raise ValueError('batch_rows must be positive')
    columns, cursor, complete = _receipt_image_columns(connection)
    if complete:
        return True
    selected = _receipt_quoted_columns(columns)
    predicate = '' if cursor is None else 'WHERE rowid > ?'
    args = (batch_rows,) if cursor is None else (cursor, batch_rows)
    rows = connection.execute(f'SELECT rowid, id, {selected} FROM spend_events {predicate} '
                              'ORDER BY rowid LIMIT ?', args).fetchall()
    for row in rows:
        _update_receipt_event_image(connection, row[1], dict(zip(columns, row[2:], strict=True)), apply_delta)
    done = len(rows) < batch_rows
    connection.execute('UPDATE receipt_snapshot_bootstrap_state SET last_rowid=?, complete=? WHERE singleton=1',
                       (rows[-1][0] if rows else cursor, int(done)))
    return done


def replay_receipt_event_images(connection, apply_delta, *, batch_rows=RECEIPT_IMAGE_BATCH_ROWS):
    """Reconcile one bounded journal batch and checkpoint in the same transaction."""
    columns, _, complete = _receipt_image_columns(connection)
    if not complete:
        raise sqlite3.IntegrityError('receipt image bootstrap is incomplete')
    changes = read_receipt_event_identity_batch(connection, batch_rows=batch_rows)
    selected = _receipt_quoted_columns(columns)
    for _, event_id in changes:
        row = connection.execute(f'SELECT {selected} FROM spend_events WHERE id=?', (event_id,)).fetchone()
        image = dict(zip(columns, row, strict=True)) if row is not None else None
        _update_receipt_event_image(connection, event_id, image, apply_delta)
    if changes:
        advance_receipt_identity_frontier(connection, changes[-1][0])
    return bool(changes)
