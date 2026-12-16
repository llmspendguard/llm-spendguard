from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {
    "DELEGATE_JOBS_DATABASE_FILENAME": "spendguard.manage.token_operations.delegate_jobs:DELEGATE_JOBS_DATABASE_FILENAME",
    "DELEGATE_JOB_LOST_STATE": "spendguard.manage.token_operations.delegate_jobs:DELEGATE_JOB_LOST_STATE",
    "DELEGATE_JOB_TERMINAL_STATES": "spendguard.manage.token_operations.delegate_jobs:DELEGATE_JOB_TERMINAL_STATES",
    "EXECUTION_STORE_DIRECTORY": "spendguard.manage.token_operations.execution_journal:EXECUTION_STORE_DIRECTORY",
    "EXECUTION_STATE_FILENAME": "spendguard.manage.token_operations.execution_journal:EXECUTION_STATE_FILENAME",
    "EXECUTION_TERMINAL_STATES": "spendguard.manage.token_operations.execution_journal:EXECUTION_TERMINAL_STATES",
    "EXECUTION_EVENTS_FILENAME": "spendguard.manage.token_operations.execution_journal:EXECUTION_EVENTS_FILENAME",
    "EXECUTION_INFERENTIAL_AUTHORITY": "spendguard.manage.token_operations.execution_journal:EXECUTION_INFERENTIAL_AUTHORITY",
    "durable_execution_has_live_process": "spendguard.manage.token_operations.execution_journal:_durable_execution_has_live_process",
    "delegate_record_archive_path": "spendguard.manage.token_operations.delegate_execution_record_store:delegate_record_archive_path",
    "delegate_record_member_exists": "spendguard.manage.token_operations.delegate_execution_record_store:delegate_record_member_exists",
    "ensure_verified_delegate_record_archive": "spendguard.manage.token_operations.delegate_execution_record_store:ensure_verified_delegate_record_archive",
    "read_delegate_record_text": "spendguard.manage.token_operations.delegate_execution_record_store:read_delegate_record_text",
    "read_delegate_record_members": "spendguard.manage.token_operations.delegate_execution_record_store:read_delegate_record_members",
    "record_background_maintenance_outcome": "spendguard.manage.token_operations.lane_queue:record_background_maintenance_outcome",
    "DELEGATE_WORKTREE_DIRECTORY": "spendguard.manage.token_operations.delegate_worktrees:DELEGATE_WORKTREE_DIRECTORY",
    "DELEGATE_WORKTREE_METADATA_FILENAME": "spendguard.manage.token_operations.delegate_worktrees:DELEGATE_WORKTREE_METADATA_FILENAME",
    "delegate_worktree_primary_cwd": "spendguard.manage.token_operations.delegate_worktrees:_delegate_worktree_primary_cwd_from_gitfile",
    "run_owned_lane_subprocess": "spendguard.manage.token_operations.process_group_reaper:run_owned_lane_subprocess",
    "current_durable_execution_id": "spendguard.manage.token_operations.execution_journal:current_durable_execution_id",
})
