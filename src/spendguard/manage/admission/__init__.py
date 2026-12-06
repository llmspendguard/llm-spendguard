from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {'LaneUnavailableRefusal': 'spendguard.manage.admission.spend_refusal_error:LaneUnavailableRefusal', 'resolve__lock': 'spendguard.manage.admission.admission_accessors:resolve__lock', 'resolve__ledger_db': 'spendguard.manage.admission.admission_accessors:resolve__ledger_db'})
