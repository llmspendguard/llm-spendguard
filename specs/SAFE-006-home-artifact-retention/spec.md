# SAFE-006 — Home Artifact Retention

**Status: DRAFT**

## Intent

Bound configured home artifact stores while preserving live state, unsettled work, and operator-made backups. The owner supplied retention and reporting requirements in SPACE STAGE 2a.

## Decision

A completed job's artifact directory is a closed unit. Nested files do not themselves make the unit live; age, owning job state, and external references determine eligibility. A candidate that cannot be evaluated is reported separately and is not deleted. Owner decision, 2026-12-14: reclaim must remove only the selected worktree's registration, retain locked worktrees, and distinguish decided refusals from incomplete evaluation or failed operations in its exit status.

The product home is private to its user. Concurrent actors in scope are that user's own processes and the user, acting at any moment, including by accident. Privacy is checked before deletion.

## Functional Requirements

- **SAFE-006-FR-01**: Evaluate configured candidates against age, owner and external references; protect known home live-state paths and operator-made backups. A delegate directory requires a readable terminal owner record and no recently modified entry. Apply owner rules by resolved location even under another category name.
- **SAFE-006-FR-02**: Accept eligible closed units despite nested JSON files or dangling links. Preserve inaccessible or otherwise unevaluable entries, naming the reason and counting them separately.
- **SAFE-006-FR-03**: At each unlink read link count and allocated blocks immediately beforehand; credit blocks only when that unlink removes the last link, including partial removals. Report observed filesystem free-space change separately and flag a difference exceeding configured tolerance. Report failures with path and reason.
- **SAFE-006-FR-04**: Preview and apply first report items removed and allocated bytes of removed files, then refusals grouped by reason, then the count that could not be evaluated. Report per-store held, eligible and refused bytes; individual refusal paths require verbose output.
- **SAFE-006-FR-05**: Preview exits successfully. Apply exits successfully if every candidate was removed or refused for a decided reason, including too recent, in use or kept by rule. Apply uses a distinct nonzero status if any candidate could not be evaluated, a removal or restore failed, or an entry is restore-blocked. Cache selection remains unchanged.
- **SAFE-006-FR-06**: Serialize reclaim runs and durably journal original path, pending path, time and run ID before rename. Pre-rename eligibility is only a filter; record the examined root's device, inode and available creation time, and a single file's size and modification time. Rename to the per-run pending name is the atomic capture. Afterwards, verify the captured identity, all applicable age bounds (including descendant modification and change times, but excluding the root's rename-induced change time), single-file size and modification time, current finished-job and ownership evidence, and open-file evidence. Restore and report the reason when any fact fails or cannot be read. A second durable write marks the entry CONFIRMED and records the post-rename facts before removal may start. An unconfirmed renamed entry must repeat every post-rename check on resume; a failed check restores it. The REMOVING recovery rule remains unchanged. Never overwrite an occupied restore destination.
- **SAFE-006-FR-07**: Retain registered worktrees containing untracked or ignored content and count their bytes; retain an execution associated with a retained worktree. Refuse a locked worktree at eligibility. Before rename, read its administrative directory from its pointer file, verify that directory's pointer names the original candidate, and journal the administrative path, device, inode and available creation time. Refuse unreadable registration evidence as `could not evaluate: worktree registration unreadable`. After file removal, remove the journaled administrative directory only through handles, only if its identity and path pointer still match and the original path is absent. Otherwise report `registration left in place: <reason>` and exit nonzero while retaining file credit. Never credit administrative bytes or run a Git prune, repair or path-based removal. Proofs: r3-1, r3c-1 and r3c-2 in `reclaim_registered_worktrees_regression_checks`.
- **SAFE-006-FR-08**: Verify the home path prevents group or other traversal before deletion; otherwise candidates are unevaluated. After journaling and renaming an eligible candidate, obtain current-user open-path evidence. Restore an in-use candidate with reason `in use`; restore and report unevaluated if the listing fails or has no usable evidence. If restoration fails or its destination is occupied, preserve the pending candidate and journal entry for recovery without overwriting the destination. Only a successful post-rename check authorizes deletion.
- **SAFE-006-FR-09**: Walk deletion through directory handles, do not follow outside symlinks or cross a filesystem boundary, and refuse replacement of an enumerated entry or unavailable safe handles rather than deleting an unverified object.

- **SAFE-006-FR-10**: Retry every restore-blocked entry on every run without age, unchanged-tree or open-file checks. Return it only using an atomic exclusive rename; unavailable primitives or occupied destinations leave both paths reported and the entry blocked. A restored entry is protected from deletion during that run.
- **SAFE-006-FR-11**: On Linux, snapshot the process mount table once per run and refuse candidates containing a mount point before walking them. An unreadable mount table makes candidates unevaluable. Retain per-entry device checks during the handle walk.

## Acceptance Scenarios

- **SAFE-006-AS-01** (FR-01, FR-02): Given an aged settled execution containing nested JSON and a dangling link, when reclaim applies, then it removes the closed unit. Oracle: unit absent. Entry point: `reclaim_home_artifacts`. Proving test: `closed_reclaim_checks` in `tests/test_home_reclaim_closed_units.py`. Core gate: yes; settled artifacts must be reclaimable without endangering live state.
- **SAFE-006-AS-02** (FR-01, FR-07): Given live state, an unsettled job, dirty registered worktrees and an under-age artifact, when reclaim applies, then they remain with their refusal reasons. Oracle: paths and reasons in report. Entry point: `reclaim_home_artifacts`. Proving tests: `closed_reclaim_checks`, `closed_reclaim_dirty_worktree_check` in `tests/test_home_reclaim_closed_units.py`; `reclaim_reference_regression_checks` in `tests/test_home_reclaim_reference_regressions.py`; `proof_retained_worktree_preserves_execution` in `tests/test_home_reclaim_retained_and_allocated.py`.
- **SAFE-006-AS-03** (FR-03, FR-04, FR-05): Given an unlink failure, when the CLI applies, then it reports the failure and removed allocation and exits nonzero. Oracle: CLI output and status. Entry point: `run_home_reclaim_cli`. Proving tests: `closed_reclaim_cli_failure_checks` in `tests/test_home_reclaim_closed_units.py`; `proof_partial_reclaim_reports_removed_blocks` in `tests/test_home_reclaim_retained_and_allocated.py`. Core gate: yes; operators must know what remains and why.
- **SAFE-006-AS-04** (FR-02, FR-08): Given an unevaluable owner, reference, privacy check or open-file listing, when reclaim runs, then it preserves the candidate and counts it as unevaluated. Oracle: preserved path and report. Entry point: `reclaim_home_artifacts`. Proving tests: `closed_reclaim_checks` in `tests/test_home_reclaim_closed_units.py`; `reclaim_path_privacy_check` in `tests/test_home_reclaim_apply_regression.py`; `proof_reclaim_post_rename` in `tests/test_home_reclaim_post_rename.py`.
- **SAFE-006-AS-05** (FR-06, FR-08): Given journaled, changed, fabricated or restore-blocked pending paths, when reclaim resumes, then only a verified recovery proceeds and independent candidates continue; an occupied restore destination is preserved. Oracle: filesystem and journal state. Entry point: `reclaim_home_artifacts`. Proving tests: `closed_reclaim_journal_recovery_check`, `closed_reclaim_run_lock_check`, `closed_reclaim_stale_intent_check` in `tests/test_home_reclaim_closed_units.py`; `resume_proof_case`, `resume_proof_tree_boundaries` in `tests/test_home_reclaim_resume_proof.py`; `journal_state_rewrite_proof`, `journal_state_partial_proof`, `journal_state_blocked_proof`, `journal_state_restore_race_proof` in `tests/test_home_reclaim_journal_states.py`.
- **SAFE-006-AS-06** (FR-03, FR-09): Given hard links, sparse allocations, an outside symlink, a replaced entry or a foreign device, when reclaim deletes, then only verified last-link allocated blocks are credited and outside or replaced objects survive. Oracle: filesystem and allocation report. Entry point: `reclaim_home_artifacts`. Proving tests: `proof_allocated_bytes_exclude_surviving_hardlink`, `proof_late_hardlink_is_not_credited`, `proof_unlink_mixed_tree_allocations`, `proof_reclaim_discrepancy_notice`, `proof_reclaim_handle_replacement_refused`, `proof_reclaim_foreign_device_refused`, `proof_reclaim_replacement_reported`, `proof_reclaim_unavailable_handles_fail_closed` in `tests/test_home_reclaim_retained_and_allocated.py`; `reclaim_external_link_check` in `tests/test_home_reclaim_apply_regression.py`.
- **SAFE-006-AS-07** (FR-08): Given a process holding a nested file, when reclaim checks after rename, then it restores the candidate and reports `in use`; after closure a later run can remove it. Oracle: path and report. Entry point: `reclaim_home_artifacts`. Proving tests: `main` in `tests/test_home_reclaim.py`; `proof_reclaim_post_rename`, `proof_reclaim_restore_failure_preserves_intent` in `tests/test_home_reclaim_post_rename.py`.
- **SAFE-006-AS-08** (FR-07, FR-03): Given a selected registered worktree and a second registered worktree whose directory is missing, when reclaim removes the first, then the second registration remains; a locked worktree is refused, and a registration failure retains removed-file credit. Oracle: worktree listing and report. Entry point: `reclaim_home_artifacts`. Proving tests: `closed_reclaim_registered_pending_check` in `tests/test_home_reclaim_closed_units.py`; `reclaim_registered_worktrees_regression_checks` in `tests/test_home_reclaim_reference_regressions.py`; `proof_reclaim_prune_failure_keeps_credit` in `tests/test_home_reclaim_retained_and_allocated.py`.
- **SAFE-006-AS-09** (FR-04, FR-05): Given removed candidates, decided refusals, unevaluable candidates or restore-blocked entries, when the CLI applies or previews, then its first summary reports removal, refusal and unevaluated counts in order, and its status follows FR-05. Oracle: CLI output and exit status. Entry point: `run_home_reclaim_cli`. Proving test: `reclaim_cli_exit_status_proof` in `tests/test_home_reclaim_exit_status.py`.
- **SAFE-006-AS-10** (FR-06): The required capture proofs are **s1-1**, replacement between filter and rename restores with an identity reason; **s1-2**, a newly added closed file restores with an age reason; **s1-3**, a rewritten single file restores; **s1-4a** and **s1-4b**, an unconfirmed capture is reverified after a crash and is removed only if still eligible; **s1-5**, an ordinary aged finished candidate is removed in one run; **s1-6**, an unconfirmed direct removal walk refuses without unlinking; and **s1-7**, a confirmed capture resumes after a crash before unlink. Proofs s1-1 through s1-3 and s1-5 are in `tests/test_home_reclaim_capture_gate.py`; s1-4a, s1-4b, s1-6 and s1-7 are in `tests/test_home_reclaim_confirmation.py`. The between-steps use deterministic seams.

- **SAFE-006-AS-11** (FR-10): Proofs **s2-1** (`proof_reclaim_s2_recreated_destination`) and **s2-2** (`proof_reclaim_s2_modified_blocked`) in `tests/test_home_reclaim_s2_restore.py` verify that a recreated destination survives and that modified blocked data is returned.
- **SAFE-006-AS-12** (FR-11): Proof **s2-3** (`proof_reclaim_s2_mount_filter`) in `tests/test_home_reclaim_s2_mounts.py` verifies mount refusal before walking and unevaluable unreadable mount tables.

## Known Gaps

- **SAFE-006-GAP-02**: The delegate writer should write its terminal record last: `src/spendguard/manage/token_operations/delegate_router.py:140` records terminal state before subsequent result and worktree writes.

## Open Questions

- **SAFE-006-OQ-01**: Owner review of this draft remains open.

## Traceability

C283 declares home artifact reclamation; `spendguard.platform.home_reclaim:reclaim_home_artifacts` selects and applies it, and `run_home_reclaim_cli` renders the operator report. The acceptance scenarios identify their requirements, entry points, and proving tests.

## Other Context

### Boundaries set by the operating system

On macOS, mounted volumes have their own device identity, so the per-entry device comparison is the mount boundary. Linux also requires mount-table inspection for same-device bind mounts.

An unprivileged process cannot list files held open by another account. The path-privacy rule ensures another account cannot reach the home; a home that was reachable earlier and is private now cannot be distinguished. Owner decision, 2026-12-14.

Allocated bytes credited at unlink need not equal physical space released because snapshots or clones may share blocks. Observed free-space change is reported separately. Owner decision, 2026-12-14.

Home artifact removal does not run ledger VACUUM.
