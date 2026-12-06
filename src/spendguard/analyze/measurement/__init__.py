from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {'record_decision': 'spendguard.analyze.measurement.guard:record_decision'})
