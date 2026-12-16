from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {
    "run_scheduled_home_reclaim": "spendguard.platform.home_reclaim:run_scheduled_home_reclaim",
    "publish_indexed_submission_audit": "spendguard.platform.home_reclaim_scan:publish_indexed_submission_audit",
    "gate_audit_lock": "spendguard.platform.home_reclaim_scan:gate_audit_lock",
    "maintain_gate_audit_index_batch": "spendguard.platform.home_reclaim_scan:maintain_gate_audit_index_batch",
    "route_lane_cli_presence": "spendguard.platform.lanes:_lane_cli_presence",
    "route_probe_cache_path": "spendguard.platform.lanes:_probe_cache_path",
    "route_lane_headroom": "spendguard.platform.platform_accessors:resolve_lane_headroom",
    "print_declared_lane_catalog": "spendguard.platform.lanes:print_declared_lane_catalog",
    "publish_distribution_stream_exclusive": "spendguard.platform.distribution_user_site:publish_distribution_stream_exclusive",
    "release_version": "spendguard.platform._version:__version__",
    "RECLAIM_DEFAULT_CACHE_DIRECTORIES": "spendguard.platform.home_reclaim:RECLAIM_DEFAULT_CACHE_DIRECTORIES",
    "RECLAIM_DEFAULT_EPHEMERAL_DIRECTORIES": "spendguard.platform.home_reclaim:RECLAIM_DEFAULT_EPHEMERAL_DIRECTORIES",
    "RECLAIM_DEFAULT_PROTECTION": "spendguard.platform.home_reclaim:RECLAIM_DEFAULT_PROTECTION",
    "RECLAIM_DEFAULT_ROTATED_LOGS": "spendguard.platform.home_reclaim:RECLAIM_DEFAULT_ROTATED_LOGS",
    "RECLAIM_DEFAULT_STATE_SNAPSHOTS": "spendguard.platform.home_reclaim:RECLAIM_DEFAULT_STATE_SNAPSHOTS",
    "RECLAIM_LSOF_EXECUTABLE_DEFAULT": "spendguard.platform.home_reclaim:RECLAIM_LSOF_EXECUTABLE_DEFAULT",
    "RECLAIM_FREE_SPACE_TOLERANCE_BYTES_DEFAULT": "spendguard.platform.home_reclaim:RECLAIM_FREE_SPACE_TOLERANCE_BYTES_DEFAULT",
    "restart_and_verify_live_mcp": "spendguard.platform.distribution_daemon:restart_and_verify_live_mcp",
    "inspect_live_mcp_service": "spendguard.platform.distribution_daemon:inspect_live_mcp_service",
    "read_live_mcp_release_status": "spendguard.platform.distribution_daemon:read_live_mcp_release_status",
})
