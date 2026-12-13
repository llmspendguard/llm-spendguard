from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(
    globals(),
    {"route_capability_thread_streams":
     "spendguard.interface.capability_thread_capture:route_capability_thread_streams",
     "registered_cli_command_name": "spendguard.interface.cli:registered_cli_command_name"},
)
