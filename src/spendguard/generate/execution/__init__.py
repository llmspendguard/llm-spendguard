from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {
    "embed_collection_cli_exit_code": "spendguard.generate.execution.embed_batch_collection:embed_collection_cli_exit_code",
    "resolve_output_budget": "spendguard.generate.execution.execution_accessors:resolve_output_budget",
    "resolve_safe_input_chars": "spendguard.generate.execution.execution_accessors:resolve_safe_input_chars",
    "provider_for": "spendguard.generate.execution.providers:provider_for",
    "cacheable_system": "spendguard.generate.execution.providers:_cacheable_system",
    "json_schema_request": "spendguard.generate.execution.schema:json_schema_request",
    "provider_default_api_roots": "spendguard.generate.execution.vendor_call:_DEFAULT_ROOT",
})
