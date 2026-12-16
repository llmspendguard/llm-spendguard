from spendguard.domain_context_surface import install_domain_context_surface


install_domain_context_surface(globals(), {
    "drain_retired_rollup_journal_batch": "spendguard.store.money_ledger.ledger_rollup_capture:drain_retired_rollup_journal_batch",
    "best_effort_ledger_function": "spendguard.store.money_ledger.ledger_writer:best_effort_ledger_function",
    "run_ledger_write": "spendguard.store.money_ledger.ledger_writer:run_ledger_write",
    "current_ledger_writer_connection": "spendguard.store.money_ledger.ledger_writer:current_ledger_writer_connection",
    "receipt_ledger_scope_matches": "spendguard.store.money_ledger.receipt_ledger_access:receipt_ledger_scope_matches",
    "ensure_ledger_utc_ms_column": "spendguard.store.money_ledger.ledger_schema_migrations:ensure_ledger_utc_ms_column",
    "LEDGER_TIMESTAMP_UTC_MS_COLUMN": "spendguard.store.money_ledger.ledger_schema_migrations:LEDGER_TIMESTAMP_UTC_MS_COLUMN",
    "LEDGER_OCCURRED_AT_UTC_MS_COLUMN": "spendguard.store.money_ledger.ledger_schema_migrations:LEDGER_OCCURRED_AT_UTC_MS_COLUMN",
    "CALLS_TIMESTAMP_UTC_MS_INDEX": "spendguard.store.money_ledger.ledger_schema_migrations:CALLS_TIMESTAMP_UTC_MS_INDEX",
    "DECISIONS_TIMESTAMP_UTC_MS_INDEX": "spendguard.store.money_ledger.ledger_schema_migrations:DECISIONS_TIMESTAMP_UTC_MS_INDEX",
    "CALL_IO_TIMESTAMP_UTC_MS_INDEX": "spendguard.store.money_ledger.ledger_schema_migrations:CALL_IO_TIMESTAMP_UTC_MS_INDEX",
    "COST_PREDICTIONS_TIMESTAMP_UTC_MS_INDEX": "spendguard.store.money_ledger.ledger_schema_migrations:COST_PREDICTIONS_TIMESTAMP_UTC_MS_INDEX",
})
