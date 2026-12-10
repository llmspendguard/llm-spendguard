from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {
    "estimate_eval_billed_cost": "spendguard.manage.admission.billed_ceiling_door:estimate_eval_billed_cost",
    "scoped_sdk_retry_count": "spendguard.manage.admission.billed_ceiling_scope:scoped_sdk_retry_count",
    "LaneUnavailableRefusal": "spendguard.manage.admission.spend_refusal_error:LaneUnavailableRefusal",
    "SpendGateRefused": "spendguard.manage.admission.spend_refusal_error:SpendGateRefused",
    "intent_family_budget_lines": "spendguard.manage.admission.intent_family_visibility:intent_family_budget_lines",
    "intent_family_budget_statuses": "spendguard.manage.admission.intent_family_visibility:intent_family_budget_statuses",
    "resolve__ledger_db": "spendguard.manage.admission.admission_accessors:resolve__ledger_db",
    "resolve__provider_of": "spendguard.manage.admission.admission_accessors:resolve__provider_of",
    "resolve__lock": "spendguard.manage.admission.admission_accessors:resolve__lock",
    "resolve_record_accepted_batch_estimate": "spendguard.manage.admission.admission_accessors:resolve_record_accepted_batch_estimate",
})
