"""Lazy compatibility surface for capability declaration decoding."""
from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {
    "CapabilityParameter": "spendguard.interface.capability_registry:CapabilityParameter",
    "CapabilitySchemaNode": "spendguard.interface.capability_registry:CapabilitySchemaNode",
    "capability_parameter_from_declaration": "spendguard.interface.capability_registry:capability_parameter_from_declaration",
    "capability_schema_from_declaration": "spendguard.interface.capability_registry:capability_schema_from_declaration",
    "validate_capability_result_contract_declarations": "spendguard.interface.capability_registry:validate_capability_result_contract_declarations",
})
