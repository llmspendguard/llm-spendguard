from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {
    "LaneUnavailableRefusal": "spendguard.manage.admission.spend_refusal_error:LaneUnavailableRefusal",
    "intent_family_budget_lines": "spendguard.manage.admission.intent_family_visibility:intent_family_budget_lines",
    "intent_family_budget_statuses": "spendguard.manage.admission.intent_family_visibility:intent_family_budget_statuses",
    "resolve__ledger_db": "spendguard.manage.admission.admission_accessors:resolve__ledger_db",
    "resolve__lock": "spendguard.manage.admission.admission_accessors:resolve__lock",
})
