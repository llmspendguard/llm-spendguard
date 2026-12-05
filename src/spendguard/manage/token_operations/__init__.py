from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {
    "run_owned_lane_subprocess": "spendguard.manage.token_operations.process_group_reaper:run_owned_lane_subprocess",
    "current_durable_execution_id": "spendguard.manage.token_operations.execution_journal:current_durable_execution_id",
})
