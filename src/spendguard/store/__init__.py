"""Storage capability-kind namespace."""

from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {
    "ledger_utc_instant": "spendguard.store.spend_search.ledger_read:ledger_utc_instant",
})
