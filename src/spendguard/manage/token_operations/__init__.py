from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {
    "DELEGATE_JOBS_DATABASE_FILENAME": "spendguard.manage.token_operations.delegate_jobs:DELEGATE_JOBS_DATABASE_FILENAME",
    "DELEGATE_JOB_LOST_STATE": "spendguard.manage.token_operations.delegate_jobs:DELEGATE_JOB_LOST_STATE",
    "DELEGATE_JOB_TERMINAL_STATES": "spendguard.manage.token_operations.delegate_jobs:DELEGATE_JOB_TERMINAL_STATES",
    "EXECUTION_STORE_DIRECTORY": "spendguard.manage.token_operations.execution_journal:EXECUTION_STORE_DIRECTORY",
    "EXECUTION_STATE_FILENAME": "spendguard.manage.token_operations.execution_journal:EXECUTION_STATE_FILENAME",
    "EXECUTION_TERMINAL_STATES": "spendguard.manage.token_operations.execution_journal:EXECUTION_TERMINAL_STATES",
    "DELEGATE_WORKTREE_DIRECTORY": "spendguard.manage.token_operations.delegate_worktrees:DELEGATE_WORKTREE_DIRECTORY",
    "DELEGATE_WORKTREE_METADATA_FILENAME": "spendguard.manage.token_operations.delegate_worktrees:DELEGATE_WORKTREE_METADATA_FILENAME",
    "delegate_worktree_primary_cwd": "spendguard.manage.token_operations.delegate_worktrees:_delegate_worktree_primary_cwd_from_gitfile",
    "run_owned_lane_subprocess": "spendguard.manage.token_operations.process_group_reaper:run_owned_lane_subprocess",
    "current_durable_execution_id": "spendguard.manage.token_operations.execution_journal:current_durable_execution_id",
})
