from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {
    "classify_anthropic_batch_coverage":
        "spendguard.analyze.reconciliation.anthropic_coverage_evidence:classify_anthropic_batch_coverage",
})
