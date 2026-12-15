from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {
    "scoped_true_down_dedup_key": "spendguard.manage.admission.budget_true_down:scoped_true_down_dedup_key",
    "capture_true_down_rows": "spendguard.manage.admission.budget_true_down:capture_true_down_rows",
    "persist_true_down_point": "spendguard.manage.admission.budget_true_down:persist_true_down_point",
    "planned_true_down_audit_ids": "spendguard.manage.admission.budget_true_down:planned_true_down_audit_ids",
    "receipt_flow_spent_total": "spendguard.manage.admission.receipt_admission_access:receipt_flow_spent_total",
    "receipt_flow_project": "spendguard.manage.admission.receipt_admission_access:receipt_flow_project",
    "route_shed_lanes": "spendguard.manage.admission.plan_admission:_shed_set",
    "route_headroom_threshold": "spendguard.manage.admission.plan_admission:_threshold",
    "BUDGET_AUXILIARY_POOL_KEY": "spendguard.manage.admission.admission_accessors:BUDGET_AUXILIARY_POOL_KEY",
    "resolve__ensure_budget_auxiliary_read_schema": "spendguard.manage.admission.admission_accessors:resolve__ensure_budget_auxiliary_read_schema",
    "exact_route_preflight": "spendguard.manage.admission.model_preflight:_preflight_one",
    "route_metered_readiness": "spendguard.manage.admission.model_preflight:metered_call_readiness",
    "estimate_eval_billed_cost": "spendguard.manage.admission.billed_ceiling_door:estimate_eval_billed_cost",
    "scoped_sdk_retry_count": "spendguard.manage.admission.billed_ceiling_scope:scoped_sdk_retry_count",
    "LaneUnavailableRefusal": "spendguard.manage.admission.spend_refusal_error:LaneUnavailableRefusal",
    "SpendGateRefused": "spendguard.manage.admission.spend_refusal_error:SpendGateRefused",
    "intent_family_budget_lines": "spendguard.manage.admission.intent_family_visibility:intent_family_budget_lines",
    "intent_family_budget_statuses": "spendguard.manage.admission.intent_family_visibility:intent_family_budget_statuses",
    "resolve__ledger_db": "spendguard.manage.admission.admission_accessors:resolve__ledger_db",
    "resolve__lock": "spendguard.manage.admission.admission_accessors:resolve__lock",
})
