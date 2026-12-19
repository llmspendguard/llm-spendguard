from spendguard.domain_context_surface import install_domain_context_surface


install_domain_context_surface(globals(), {
    "drain_spend_deadletter_events": "spendguard.store.money_ledger.ledger_deadletter:drain_spend_deadletter_events",
    "LLM_USD_COLS": "spendguard.store.money_ledger.ledger:LLM_USD_COLS",
    "maintain_closed_day_rollups": "spendguard.store.money_ledger.ledger:maintain_closed_day_rollups",
    "reporting_rollup_open_day": "spendguard.store.money_ledger.ledger_daily_rollup:reporting_rollup_open_day",
    "receipt_closed_days_ready": "spendguard.store.money_ledger.ledger_daily_rollup:receipt_closed_days_ready",
    "read_closed_day_change_counter": "spendguard.store.money_ledger.ledger_daily_rollup:read_closed_day_change_counter",
    "ReceiptRollupNotReady": "spendguard.store.money_ledger.ledger_receipt_est_rollup:ReceiptRollupNotReady",
    "receipt_rollups_are_required": "spendguard.store.money_ledger.ledger_receipt_est_rollup:receipt_rollups_are_required",
    "read_receipt_settlement_rollup_by_project": "spendguard.store.money_ledger.ledger_receipt_settlement_rollup:read_receipt_settlement_rollup_by_project",
    "read_receipt_settlement_rollup": "spendguard.store.money_ledger.ledger_receipt_settlement_rollup:read_receipt_settlement_rollup",
    "require_ready_receipt_rollups": "spendguard.store.money_ledger.ledger_receipt_est_rollup:require_ready_receipt_rollups",
    "best_effort_ledger_function": "spendguard.store.money_ledger.ledger_writer:best_effort_ledger_function",
    "append_spend_deadletter_event": "spendguard.store.money_ledger.ledger_writer:append_spend_deadletter_event",
    "append_locked_spend_deadletter_event": "spendguard.store.money_ledger.ledger_writer:append_locked_spend_deadletter_event",
    "locked_spend_deadletter_path": "spendguard.store.money_ledger.ledger_writer:locked_spend_deadletter_path",
    "enqueue_ledger_write": "spendguard.store.money_ledger.ledger_writer:enqueue_ledger_write",
    "current_ledger_writer_connection": "spendguard.store.money_ledger.ledger_writer:current_ledger_writer_connection",
    "drain_retired_rollup_journal_batch": "spendguard.store.money_ledger.ledger_rollup_capture:drain_retired_rollup_journal_batch",
    "receipt_ledger_scope_matches": "spendguard.store.money_ledger.receipt_ledger_access:receipt_ledger_scope_matches",
    "run_ledger_write": "spendguard.store.money_ledger.ledger_writer:run_ledger_write",
})
