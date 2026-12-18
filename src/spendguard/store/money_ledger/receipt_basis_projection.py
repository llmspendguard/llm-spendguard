"""Transactional day/basis aggregates for the receipt's exact ledger projection."""
import sqlite3

from .ledger import SPEND_EVENT_NANO_COLUMNS, USD_COLS

RECEIPT_BASIS_IMAGE_COLUMNS = (
    'day', 'cost_basis', 'is_meta', 'reconciled', 'status',
    *(SPEND_EVENT_NANO_COLUMNS[column] for column in USD_COLS),
)


def initialize_receipt_basis_totals(connection):
    """Create storage before the event capture schema is activated."""
    connection.execute('CREATE TABLE IF NOT EXISTS receipt_basis_totals '
                       '(day TEXT, basis TEXT, nanos INTEGER NOT NULL, n INTEGER NOT NULL, '
                       'PRIMARY KEY(day,basis))')


def apply_receipt_basis_delta(connection, old, new):
    """Apply one prior/current image in the caller's image checkpoint transaction."""
    for sign, image in ((-1, old), (1, new)):
        if (image is None or image['is_meta'] != 0 or image['reconciled'] != 0
                or (image['status'] or '') in ('void', 'reversed')
                or (image['cost_basis'] or '') == 'unpriced'):
            continue
        day, basis = image['day'], image['cost_basis']
        amount = sum(image[SPEND_EVENT_NANO_COLUMNS[column]] or 0 for column in USD_COLS)
        existing = connection.execute('SELECT nanos,n FROM receipt_basis_totals WHERE day IS ? AND basis IS ?',
                                      (day, basis)).fetchone()
        if existing is None:
            if sign < 0:
                raise sqlite3.IntegrityError('receipt basis image has no prior aggregate')
            connection.execute('INSERT INTO receipt_basis_totals VALUES (?, ?, ?, 1)', (day, basis, amount))
            continue
        nanos, count = existing[0] + sign * amount, existing[1] + sign
        if count == 0:
            if nanos != 0:
                raise sqlite3.IntegrityError('receipt basis aggregate did not balance')
            connection.execute('DELETE FROM receipt_basis_totals WHERE day IS ? AND basis IS ?', (day, basis))
        else:
            connection.execute('UPDATE receipt_basis_totals SET nanos=?,n=? WHERE day IS ? AND basis IS ?',
                               (nanos, count, day, basis))
