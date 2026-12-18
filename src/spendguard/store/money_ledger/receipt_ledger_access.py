"""Call-time access to receipt inputs owned by this context."""


def receipt_ledger_scope_matches(path):
    from . import ledger_writer
    return ledger_writer.ledger_bulk_scope_matches(path)


