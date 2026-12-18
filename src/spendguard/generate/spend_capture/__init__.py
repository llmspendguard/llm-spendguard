from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {
    "spool_capture_gap_diagnostic": "spendguard.generate.spend_capture.realtime_log_append:spool_capture_gap_diagnostic",
    "receipt_residency_snapshot": "spendguard.generate.spend_capture.claudecode:receipt_residency_snapshot",
    "receipt_codex_session_snapshots": "spendguard.generate.spend_capture.codex:receipt_codex_session_snapshots",
    "residency_summary_lines": "spendguard.generate.spend_capture.claudecode:residency_summary_lines",
})
