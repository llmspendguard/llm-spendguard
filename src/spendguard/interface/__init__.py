from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(
    globals(),
    {
        "prune_cold_capability_catalogs": "spendguard.interface.capability_catalog_connection:prune_cold_capability_catalogs",
        "print_realized_routing_cli_result": "spendguard.interface.capability_result_projection:print_realized_routing_cli_result",
        "project_capability_result_disclosure": "spendguard.interface.capability_result_projection:project_capability_result_disclosure",
        "registered_cli_command_name": "spendguard.interface.cli:registered_cli_command_name",
        "render_call_time_disclosure_text": "spendguard.interface.capability_result_projection:render_call_time_disclosure_text",
        "route_capability_thread_streams": "spendguard.interface.capability_thread_capture:route_capability_thread_streams",
    },
)
