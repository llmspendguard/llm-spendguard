from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {
    "provider_default_api_roots": "spendguard.generate.execution.vendor_call:_DEFAULT_ROOT",
})
