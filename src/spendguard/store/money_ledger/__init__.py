from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {"best_effort_ledger_function": "spendguard.store.money_ledger.ledger_writer:best_effort_ledger_function", "run_ledger_write": "spendguard.store.money_ledger.ledger_writer:run_ledger_write", "current_ledger_writer_connection": "spendguard.store.money_ledger.ledger_writer:current_ledger_writer_connection", "locked_spend_deadletter_path": "spendguard.store.money_ledger.ledger_writer:locked_spend_deadletter_path"})
