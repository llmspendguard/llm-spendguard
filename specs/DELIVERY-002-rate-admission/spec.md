# DELIVERY-002 — Rate Admission

## Intent

**Status: DRAFT**


> *No user sees a 429.* A universal admission layer paces per-vendor TPM, self-calibrates from 429 **and** success headers, and PARKS a rate-blocked task; a batch fan can't starve realtime of a governor slot; the planner predicts the ceiling breach and paces/batches BEFORE it happens.

Source: INTENT.md:112–114.

## Decision

No additional owner decision is recorded for this guarantee.

## Functional Requirements

- **DELIVERY-002-FR-01**: All callers receive per-vendor TPM admission; no user sees a 429. Learn from both 429 and successful response headers; durably park rate-blocked work without spending an attempt. Protect realtime from batch slot starvation and predict a ceiling breach early enough to actually pace or batch work.


## Acceptance Scenarios

- **DELIVERY-002-AS-applied-deadline** (owner 2026-12-15 12:45, 13:02, 15:06; 2026-12-21): Adapter success and failure results and typed lane refusals expose the whole-call `applied_deadline_s`, its `deadline_basis`, and `deadline_attempts` recording each lane or provider, timeout and elapsed seconds. A retry, substitute or metered fallback receives only the remaining whole-call deadline. A metered provider whose client default is unknown reports `None` and `provider_default_unknown`; no default is invented. Ledger persistence requires a separate bounded, background-owned migration and is deferred.

- **DELIVERY-002-AS-local-lane-window** (owner 2026-12-15 12:45, 13:02, 15:06): When cross-process admission is disabled or unavailable, in-process lane admissions still respect the current learned lane window; existing holders remain counted until release.
  - Cross-process slot and in-process lane-window admission checks use the configured `dispatch.lane_admission_poll_ms` interval, bounded by the remaining deadline. Regression coverage: `tests/test_dispatch_lane_shared_window.py`. Owner 13:02 directs shipping working behaviour and iterative simplification; 15:06 requires code and tests within time bounds.

- **DELIVERY-002-AS-lane-rate-rejection** (owner 2026-12-15 12:45, 13:02, 15:06; UNPROVEN): A lane rate-limit rejection releases its host-wide slot, records the rejection, reduces the shared lane window, and is retried only after deadline-bounded backoff and renewed admission. A response with usage, a partial body, or completion bytes is not retried. A deadline that cannot accommodate another attempt yields a typed rate-limited refusal with retry timing; the free recovery hold also backs off within the caller's deadline. Successful calls grow the shared window toward its configured ceiling.
  - Retry evidence applies only to the immediate retry of the rejected attempt. Later queue polls must record their own admission, and every backoff releases the slot until the next attempt. Each substitute and poll shares the original caller deadline and receives no more than its remaining time. Regression coverage: `tests/test_lane_rate_limit_rejection_evidence.py`.
  - For unstructured quota failures, a numeric provider retry-after remains a floor for recovery backoff, subject to the caller's remaining deadline. Regression coverage: `tests/test_lane_failure_evidence_classes.py`.
  - Retry-safety basis: [Z.ai's error table](https://docs.z.ai/api-reference/api-code) identifies 1302 as an HTTP 429 rate-limit rejection; all 175 observed zai-coding 1302 ledger rows on 2026-12-21 returned in 0.24–0.94 seconds without usage or cost; the existing metered adapter already re-admits provider 429s. Whether Z.ai counts a rejected request against plan quota is undocumented; window reduction and backoff bound repeated rejections.
  - Owner 12:45: preserve compact past records; 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds. Proving test for hold backoff: `tests/test_hold_free_recovery_admission_budget.py`.

- **DELIVERY-002-AS-lane-sized-deadline**: Under the owner directions of 2026-12-15 at 13:02 and 15:06, an implicit subscription lane deadline uses the shared measured, input-sized vendor budget, floored by the lane minimum and capped by the lane maximum. An explicit caller timeout takes precedence within the cap; an unknown budget uses the lane floor. Retries share the same lifecycle deadline, and failed attempt timing records its budget basis.

- **DELIVERY-002-AS-task-deadlines**: A queued task has one admission deadline. Its execution deadline is set once at the admission commit immediately before the provider request write, after setup and pipe readiness. Retries and broker transport retain that deadline; incremental responses cannot extend it. Proving tests: `tests/test_kimi_daemon_acp_server.py`, `tests/test_codex_daemon_app_server.py`, and `tests/test_codex_broker_attach_budget.py`. Owner 2026-12-15 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.

- **DELIVERY-002-AS-direct-zai-retry-deadline**: A direct z.ai request uses one lifecycle deadline for the initial request and all retries, including backoff; a retry cannot extend the caller's budget. Proving tests: `tests/test_lane_failure_evidence_classes.py` and `tests/test_lane_task_deadline_ast.py`. Owner 2026-12-15 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.

- **DELIVERY-002-AS-warm-pipe-deadline**: A full warm-worker pipe must respect the absolute admission deadline even when lease watchdog recycling is disabled; expiry refuses admission and transfers the worker to recovery before its slot can be reused. Proving test: `tests/test_codex_pool_admission_bounds.py`. Owner 2026-12-15 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.

- **DELIVERY-002-AS-pool-recovery-unavailable**: When every Codex pool worker has failed recovery, callers receive a named pool-unavailable cause within their admission deadline while recovery retains exclusive ownership of each worker and retries in the background. Successful recovery restores capacity. Proving test: `tests/test_codex_pool_admission_bounds.py`. Owner 2026-12-15 12:45: retain work and compact records; 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.

- **DELIVERY-002-AS-pool-recovery-shutdown**: Pool shutdown signals recovery workers, shuts down their workers, and waits a bounded time for recovery threads; process-global pool shutdown also runs at exit. Proving test: `tests/test_codex_pool_recovery_shutdown.py`. Owner 2026-12-15 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.

- **DELIVERY-002-AS-cold-floor** (cold metered pacing decision)
  - Given: A cold metered governor bucket has its catalog-derived TPM limit, without configured or learned limits.
  - When: Two estimates consume most of the initial capacity at a frozen clock, and a third exceeds the remaining capacity.
  - Then: The first two TPM decisions admit immediately and the third requests a positive wait, independently of downstream gates and scheduler delays.
  - Proving test: `tests/test_dispatch_no_429_storm.py` guard 1.
  - Owner 2026-12-15 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.

- **DELIVERY-002-AS-01** (formerly AS-001 — UNPROVEN)
  - Given: Provider A permits 100 tokens per minute, an 80-token batch is admitted, and a 30-token task is queued in the same fake-clock minute.
  - When: Call the unlabelled public adapter, then advance the clock to the next minute.
  - Then: The task parks without an attempt and later dispatches without a caller-visible 429.
  - Oracle: Through unlabelled public `adapters.call`, with provider A at 100 tokens/minute, one 80-token batch already admitted, and a 30-token task queued, a fake clock remains in the same minute: the second task parks with zero attempts; after the minute rolls it dispatches once and returns its result. Both IDs are conserved and the caller sees no 429.
  - Entry point: `adapters.call`
  - Proving test: none yet
  - Core gate: yes
  - Reason: Parking before dispatch and protecting the caller from a 429 are the central admission guarantee.

- **DELIVERY-002-AS-02** (formerly AS-reserve — UNPROVEN)
  - Given: Default configuration has two governor slots.
  - When: Submit two blocked batch jobs followed by a realtime job.
  - Then: Realtime gets a slot and all IDs receive dispositions.
  - Oracle: With default configuration and two governor slots, submit two blocked batch jobs followed by a realtime job: realtime enters a slot while at most one batch holds a slot (the reservation policy is PROPOSED; the supported guarantee is absence of starvation); all three IDs eventually receive dispositions.
  - Entry point: `dispatch.Governor.acquire`
  - Proving test: none yet
  - Core gate: yes
  - Reason: Realtime must not be starved by batch work.

- **DELIVERY-002-AS-03** (formerly AS-429-learning — UNPROVEN)
  - Given: A structured 429 header specifies a 100-token-per-minute limit.
  - When: The governor observes the header and admits a subsequent task.
  - Then: Subsequent admission uses the learned vendor limit without exposing the 429.
  - Oracle: `dispatch.Governor` observes a structured 429 header specifying a 100-token/minute limit; the subsequent admission uses 100 for that vendor and exposes no 429 to the caller.
  - Entry point: `dispatch.Governor`
  - Proving test: none yet

- **DELIVERY-002-AS-04** (formerly AS-success-learning — UNPROVEN)
  - Given: A successful response advertises 200 tokens per minute after an earlier 100 limit.
  - When: Admit subsequent work.
  - Then: The new vendor limit is used.
  - Oracle: A successful response advertises 200 tokens/minute after an earlier 100 limit; subsequent admission uses 200 for that vendor.
  - Entry point: `adapters.call` (success response learning and subsequent admission)
  - Proving test: none yet

- **DELIVERY-002-AS-05** (formerly AS-isolation — UNPROVEN)
  - Given: Provider B has an independently configured 300-token limit.
  - When: Learn provider A’s 100-token limit.
  - Then: Provider B’s limit remains unchanged.
  - Oracle: Learning provider A's 100-token limit leaves provider B's independently configured 300-token limit unchanged.
  - Entry point: `adapters.call` (provider response learning); `dispatch.learned_limits` (inspection)
  - Proving test: none yet

- **DELIVERY-002-AS-06** (formerly AS-prevent — UNPROVEN)
  - Given: The backlog is 120 tokens and 100 are available in the current minute.
  - When: Run the queue planner.
  - Then: Excess work is delayed or batched and all IDs are accounted for.
  - Oracle: `queue_planner.plan_loop` sees 120 tokens of backlog against 100 available in the current minute: at most 100 dispatch in that window and the remainder is actually delayed or batched; all IDs are accounted for.
  - Entry point: `queue_planner.plan_loop`
  - Proving test: none yet

- **DELIVERY-002-AS-07** (formerly AS-cross-process — UNPROVEN)
  - Given: Two processes each reserve 60 tokens against the same 100-token window.
  - When: Reserve concurrently.
  - Then: At most one reservation enters the window.
  - Oracle: Two processes reserve 60 tokens each against the same 100-token window using `xp_rate_window.reserve`; at most one reservation enters that window and the other waits or parks.
  - Entry point: `xp_rate_window.reserve`
  - Proving test: none yet

- **DELIVERY-002-AS-07a** (cross-process request-window measurement)
  - Given: Processes contend for a shared request-count window.
  - When: Admissions are measured under load.
  - Then: Every sliding window of recorded admission timestamps stays within the configured cap. The measurement uses the clock sampled inside the write transaction, so a delayed return to a worker cannot move an admission into a later window.
  - Proving tests: `tests/test_xp_rate_window_multiprocess.py`, `tests/test_xp_rate_worker_admission_clock.py`.
  - Owner 2026-12-15 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.

- **DELIVERY-002-AS-08** (formerly AS-unknown — UNPROVEN)
  - Given: The provider limit is unknown.
  - When: Request public admission.
  - Then: Capacity is reported unknown and the task is not silently lost.
  - Oracle: With no known provider limit, public admission reports capacity unknown rather than claiming a measured limit; a task is never silently lost.
  - Entry point: Public admission; exact entry point unspecified
  - Proving test: none yet

- **DELIVERY-002-AS-09** (formerly AS-oversized — UNPROVEN)
  - Given: A 120-token request faces a 100-token window.
  - When: Request admission.
  - Then: The oversized request enters alone or is explicitly refused.
  - Oracle: A 120-token request against a 100-token window enters alone, or is explicitly refused; no other task consumes the same capacity concurrently.
  - Entry point: `xp_rate_window.reserve`
  - Proving test: none yet

- **DELIVERY-002-AS-10** (formerly AS-park-deadline — UNPROVEN)
  - Given: Blocked task A reaches its deadline before capacity returns.
  - When: Process the parked task.
  - Then: A receives an explicit deadline disposition without a send or attempt.
  - Oracle: A blocked task A reaches its deadline before capacity returns: A has one explicit deadline disposition, zero provider sends and zero consumed attempts.
  - Entry point: `lane_queue.settle`
  - Proving test: none yet

- **DELIVERY-002-AS-11** (formerly AS-other-surfaces — UNPROVEN)
  - Given: Known limits block one ID on each of SDK, raw HTTP and batch surfaces.
  - When: Submit each ID through its entry point.
  - Then: Each is admitted or parked without a caller-visible 429 and reaches a disposition.
  - Oracle: SDK, raw HTTP and batch entry points each submit one rate-blocked ID with known limits: each is admitted or parked with no caller-visible 429 and exactly one eventual disposition.
  - Entry point: SDK, raw HTTP and batch entry points; exact entry points unspecified
  - Proving test: none yet

- **DELIVERY-002-AS-12** (formerly AS-G30 — PROPOSED, UNPROVEN)
  - Given: A deadline is already impossible.
  - When: Invoke `StormCoalescer`.
  - Then: The outcome is explicitly late or refused.
  - Oracle: With a deadline already impossible, `StormCoalescer` returns an explicit late or refused outcome rather than claiming on-time delivery. The selection of that outcome and agentic coalescing are proposed.
  - Entry point: `StormCoalescer`
  - Proving test: none yet

  The realtime callback deadline test waits for child readiness under a separate runner-calibrated startup ceiling; only after readiness does its coordinator watchdog start. A deliberately delayed child verifies this separation. This keeps the deadline proof usable under load in support of the owner’s 2026-12-15 13:02 working-behaviour and 15:06 time-bound testing instructions.

- **DELIVERY-002-AS-13** (formerly AS-G37 — PROPOSED, UNPROVEN)
  - Given: Required enforcement is active and the rate store fails; consider separately the absence of required enforcement.
  - When: Reserve through the rate window.
  - Then: Required mode refuses; the nonrequired policy warns and proceeds.
  - Oracle: With `require()` enforcement and a rate-store infrastructure failure, `xp_rate_window.reserve` refuses and sends zero provider calls; absent required enforcement the policy warns and proceeds (SAFE-002). Cross-process propagation remains proposed.
  - Entry point: `xp_rate_window.reserve`
  - Proving test: none yet

- **DELIVERY-002-AS-14** (owner 2026-12-15 12:45, 13:02, 15:06)
  - Given: The shared rate store reports transient SQLite contention.
  - When: The reservation's own deadline expires while retrying that contention.
  - Then: Refuse with the saturated rate-window deadline; an earlier inherited ledger deadline remains a ledger reservation deadline, and cancellation remains distinct.
  - Proving test: `tests/test_rate_window_store_error_is_not_a_deadline.py` (`busy_store_past_deadline_still_reports_deadline`)

- **DELIVERY-002-AS-codex-lease-retry** (owner 2026-12-15 12:45, 13:02, 15:06; UNPROVEN)
  - Given: A Codex turn has a session lease to record and the ledger write fails or times out.
  - When: The turn completes and the existing background owner retries bookkeeping.
  - Then: The caller receives the turn result; lease intent is recorded as a new kind in the existing durable charge fallback journal, not an independent spool or an OS-temp tier. The independent lease spool existed only in unreleased branch work, so no migration is required. Its append uses the journal's bounded admission and torn-write recovery. The background owner replays lease intents in order and idempotently across restart, retaining evidence it cannot safely replay. Replay and the session reaper share one exclusion: a pending journaled lease prevents reaping, and replay cannot revive a session already ended by the reaper. No whole-ledger read, file-tree scan, or WAL maintenance runs on the request path.
  - Proving test: pending verification of the complete recovery path.
  - Owner 12:45: retain compact past records and drop unfinished work older than 24 hours while keeping its record; 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.

- **DELIVERY-002-AS-codex-handshake-backoff** (owner 2026-12-15 13:02, 15:06)
  - Given: Fifty effective pool slots have workers whose initialize handshake never completes.
  - When: Each slot encounters three simulated failed recovery attempts.
  - Then: The retry waits increase according to the configured backoff, at most 150 spawn attempts occur in that simulated window, and lane health reports all 50 degraded slots.
  - Proving test: `tests/test_codex_daemon_worker_pool.py` (`test_pool_handshake_timeouts_back_off_and_reach_lane_health`); this is a deterministic simulation of existing retry behavior, not a real-process load test.
  - Owner 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.

- **DELIVERY-002-AS-fan-admission-races** (owner 2026-12-15 12:45, 13:02, 15:06)
  - Given: A fan task may use any executor and lane, including metered API execution, or multiple hedged legs sharing one task state.
  - When: A leg prepares its inputs and reaches its provider call, or a peer refuses admission after another leg has been admitted.
  - Then: Every execution path passes the same admission transition immediately after input preparation and before its provider call. A preparation that outlasts admission is refused without a provider call. Once any leg is admitted, peer refusals cannot decide the task outcome: any admitted success wins, otherwise an admitted leg's real failure is returned.
  - Given: A two-phase broker reserves a worker and awaits the client's admission commit, or all bounded handlers are occupied.
  - When: The request's absolute admission deadline expires before the commit reply, or another client connects silently.
  - Then: The broker releases the reservation and handler on deadline and refuses the task; the client must not send a late go. The accept thread never reads clients; each bounded handler owns its connection's reads and publishes the admission reply to the waiting provider worker.
  - Proving tests: `tests/test_lane_fan_admission_clock.py`, `tests/test_codex_broker_attach_budget.py`.
  - Owner 12:45: retain compact history and drop unfinished work older than 24 hours while keeping its record; 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.

- **DELIVERY-002-AS-fan-admission-deadline** (owner 2026-12-15 12:45, 13:02, 15:06)
  - Given: A fan task has a single coordinator admission deadline, including a zero or negative budget.
  - When: The coordinator's deadline races a local worker or a broker reservation, or the broker's handler slots are full.
  - Then: One locked state transition decides admission or refusal. A refused task never starts a provider turn; an admitted task uses the execution clock and cannot subsequently be refused by the coordinator. A warm Codex worker commits immediately before `turn/start`, after checkout and thread setup; setup failure or expiry leaves admission unconsumed, and refusal returns the worker to the pool. A two-phase broker reserves a slot and starts only after the client commits admission; its request send and reservation wait are bounded by the absolute admission deadline, releasing the connection on expiry. For a legacy broker, the client reconnects if needed, checks the deadline and commits immediately before sending the handoff; the old broker receives no admission deadline. A legacy client receives the broker's legacy refusal format.
  - Proving tests: `tests/test_lane_balance_expired_deadline.py`, `tests/test_codex_pool_deadline_reuse.py`, `tests/test_codex_broker_attach_budget.py`, `tests/test_codex_pool_admission_bounds.py`.
  - Owner 12:45: keep compact history and drop unfinished work older than 24 hours while retaining its record; 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.
- **DELIVERY-002-AS-health-read-unreviewed** (owner 2026-12-15 12:45, 13:02, 15:06)
  - Given: A health snapshot cannot be read, or a sweep's setup exceeds its warm-up deadline.
  - When: A receipt or reliability sweep reports health.
  - Then: The failure and its reason are reported as UNREVIEWED; a sweep does not declare all healthy or exit successfully. Existing records remain intact.
  - Proving tests: `tests/test_reliability_unmeasured_health.py` (`test_health_read_failure_is_unreviewed_in_alert_and_sweep`, `test_reliability_empty_warmup_reports_actual_reason`).
  - Owner 12:45: retain compact past records; 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.

- **DELIVERY-002-AS-unmeasured-probe-target-and-timeout** (owner 2026-12-15 12:45, 13:02, 15:06)
  - Given: A keyed provider has no derivable probe target, or a probe times out with a budget clipped by the overall deadline.
  - When: The reliability sweep reports and persists its results.
  - Then: A deadline-aborted resource is unmeasured, the sweep is UNREVIEWED and exits 1, and any previous measurement and its age remain intact. A missing probe target is reported on receipts and its prior healthy key is not actionable until a real measurement replaces the unmeasured state; a later deadline does not erase that state. A completed timeout, including one with a clipped budget that finishes before the deadline, is a measured failure and exits 2 when the sweep is otherwise complete. Health records and their reads distinguish resource kind as well as name, including existing records.
  - Proving tests: `tests/test_reliability_deadline_preserves_measurement.py`, `tests/test_reliability_unmeasured_health.py`.
  - Probe deadline fixtures isolate SDK loading and estimate setup so host-dependent warm-up does not decide probe assertions; the separate warm-up overrun test retains the real UNREVIEWED contract. Owner 2026-12-15 13:02: ship working behaviour; 15:06: complete code and tests within time bounds.
  - Implementation status: kind-qualified health storage and legacy compatibility are implemented, including an overlay that retains legacy rows while preferring kind-qualified writes.

- **DELIVERY-002-AS-health-outcome-reasons** (owner 2026-12-15 12:45, 13:02, 15:06)
  - Given: Multiple probe, target, health read, write, or deadline failures occur during a sweep.
  - Then: The shared outcome accumulates their reasons in order without duplicates; CLI text, CLI JSON, API and MCP retain every cause, including when an MCP deadline interrupts a health read.
  - Proving tests: `tests/test_reliability_failed_exit.py` (`test_pairwise_outcome_sources_are_preserved_on_every_surface`, `test_missing_target_and_probe_exception_accumulate_across_surfaces`, `test_mcp_deadline_preserves_probe_exception`).
  - Owner 12:45: retain records; 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.

- **DELIVERY-002-AS-health-write-failure** (owner 2026-12-15 13:02)
  - Given: A completed health sweep cannot persist its results.
  - Then: The CLI exits 1 and reports UNREVIEWED; the shared API and MCP health operation reports UNREVIEWED, partial results and the storage failure without claiming the result was cached.
  - Proving test: `tests/test_health_sweep_phase_contract.py`.

- **DELIVERY-002-AS-stale-health-ledger-read** (owner 2026-12-15 12:45, 13:02, 15:06)
  - Given: A health alert examines stale successful lane snapshots in the ledger.
  - When: The ledger and health table exist, the reader uses the public deadline-bounded ledger-read API to select successful snapshots older than the configured cutoff; absent data produces no rows.
  - Then: The read does not initialize or modify the ledger, and read failures remain visible as UNREVIEWED.
  - Proving tests: `tests/test_reliability_unmeasured_health.py` (`test_stale_healthy_snapshot_reads_only_old_successes`, `test_stale_health_snapshot_uses_ledger_read_api`, `test_health_read_failure_is_unreviewed_in_alert_and_sweep`).
  - Owner 12:45: retain past records; 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.

- **DELIVERY-002-AS-sweep-exception-boundaries** (owner 2026-12-15 12:45, 13:02, 15:06)
  - Each lane and metered probe has an exception boundary: an ordinary exception becomes an ordered cause containing its type and message, and the sweep continues. Process interrupts are not caught.
  - Every sweep and remediation return renders the complete accumulated causes through the shared outcome. A reconciliation exception yields UNREVIEWED and partial on every surface, with the exception appended even after healthy probes.
  - Proving tests: `tests/test_reliability_exception_boundaries.py`, `tests/test_health_sweep_phase_contract.py`.
  - Owner 12:45: retain past records; 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.

- **DELIVERY-002-AS-health-sweep-probe-seam** (owner 2026-12-15 13:02, 15:06)
  - Given: A reliability sweep includes registered lanes, including disabled lanes.
  - When: Metered probes finish and lane probing begins.
  - Then: The sweep requests all registered lanes through the same injectable lane probe used elsewhere, preserving offline fixtures and deadline scheduling.
  - Proving tests: `tests/test_reliability_unmeasured_health.py` (`test_reliability_requests_disabled_lanes`, `test_reliability_probes_disabled_registered_lane`); `tests/test_health_sweep_phase_contract.py`.
  - Owner 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.

- **DELIVERY-002-AS-health-sweep-write-failure** (owner 2026-12-15 12:45, 13:02, 15:06)
  - Given: A completed reliability sweep cannot persist its health results.
  - When: The sweep reports in text or JSON mode.
  - Then: It reports the write failure and UNREVIEWED, exits 1, and does not notify using stale health rows.
  - Proving test: `tests/test_reliability_failed_exit.py` (`test_reliability_health_write_failure_is_unreviewed`).
  - Owner 12:45: retain past records; 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.

## Known Gaps

Pool resilience (owner 2026-12-15 12:45, 13:02, 15:06): broker pool workers serve one-shot turns without MCP servers; interactive delegates retain their MCP policy. Failed pool spawns recover with bounded per-slot backoff rather than restarting the owner. Attach and owner-start budgets are independent, and a held owner lock prevents a redundant start. The pool monitor publishes degradation for lane health without a synchronous broker call. Serving must not wait for ledger bookkeeping; durable retry must preserve active-session exclusion against the reaper. That bookkeeping guarantee remains open until the complete recovery path is implemented and proved.

- **DELIVERY-002-KG-01** `docs/ARCHITECTURE.md:30`: “PARTIAL — In-memory Future-based prospective queue. Cohorts flush at realtime budget, maximum wait, or idle gap; rolling reservations and pacing determine realtime versus Batch execution. Failed/missing keyed items alone retry; a batch submission failure is not bisected into repeated purchases. Bounded close warns about abandoned work. Coalescing is deterministic and has no per-call deadline/SLA flush.”
- **DELIVERY-002-KG-02** `docs/ARCHITECTURE.md:33`: “PARTIAL — Shared-horizon, urgency-aware whole-job planning and execution, priced budget checks, checkpointed realtime bulk delegation and persisted batch handles. Batch leg is OpenAI only; submission failure/unsupported vendors fall back to realtime with reporting. Per-intent grouping takes the first nonempty system/schema rather than partitioning heterogeneous contracts.”
- **DELIVERY-002-KG-03** `docs/ARCHITECTURE.md:37`: “PARTIAL — SQLite cross-process second/minute request/token reservations and deadlines; oversized requests run alone. Some SQLite infrastructure errors fail open. This is admission accounting, not durable job ownership.”
- **DELIVERY-002-KG-04** `docs/ARCHITECTURE.md:38`: “PARTIAL — Separate SQLite durable lease queue: fingerprint deduplication, completed-result reuse, priority/deadline/retry/lease expiry, batch ownership and adoption, pause/recovery, archival purge and migration. Saturation parks without burning attempts. Predictive batch offload defaults off. Stored result JSON is capped at 4,000 bytes and can become unparsable, yielding an empty result.”
- **DELIVERY-002-KG-05** `docs/ARCHITECTURE.md:80`: “PARTIAL — Unix-socket broker shares the pool across local clients; connection failure can use a local pool rather than preserving a single host-wide cap.”
- **DELIVERY-002-KG-06** `docs/ARCHITECTURE.md:103`: “PARTIAL — Durable pre-submit manifests, lease IDs, orphan adoption and terminal completeness proofs, preventing accepted batch rebuy. Provider acceptance and local persistence are not atomic. Polling calls the OpenAI-only status helper even for Anthropic, leaving that path erroneous until expiry.”
- **DELIVERY-002-KG-07** `docs/ARCHITECTURE.md:143`: “PARTIAL — SDK interception for OpenAI/Anthropic realtime, Responses, embeddings, batches and streaming, plus budgets, explicit refusals, external-cost gate and accepted-batch booking. Incidental errors can fail open. `require()` proves at least one patch when SDKs are present, not every surface; no installed SDK passes vacuously. Unknown prices are loudly recorded as unpriced zero, not invented. Abandoned streams and fine-tuning training cost are not fully captured.”
- **DELIVERY-002-KG-08** `docs/ARCHITECTURE.md:166`: “PARTIAL — Best-effort httpx/requests/urllib response capture with SDK duplicate suppression. **Capture only, no pre-spend enforcement**; streams and some oversized/unknown-length bodies are skipped.”
- **DELIVERY-002-KG-09** `docs/ARCHITECTURE.md:318`: “PARTIAL — Success-callback accounting, skipping already-gated SDK paths; capture only, not pre-spend enforcement.”
- **DELIVERY-002-KG-10** `docs/ARCHITECTURE.md:319`: “PARTIAL — boto3 response capture; streams are not consumed and unknowns remain unpriced. No admission gate.”
- **DELIVERY-002-KG-11** `docs/ARCHITECTURE.md:320`: “PARTIAL — Sync/async generation and embedding capture; no streaming capture or pre-spend enforcement, with best-effort failure handling.”
- **DELIVERY-002-KG-12** `docs/ARCHITECTURE.md:387`: “Prospective coalescing already exists. Its missing pieces are agentic coalescing policy and per-call deadline/SLA flush, not the accumulation queue itself.”
- **DELIVERY-002-KG-13** `docs/ARCHITECTURE.md:389`: “Anthropic submit/collect exists, but whole-job batch execution is OpenAI-only and tracker polling is not provider-correct throughout. Optional durable storm execution is not default wiring.”
- **DELIVERY-002-KG-14** `docs/ARCHITECTURE.md:390`: “Codex pool admission hardening exists; broker failure/local fallback weakens a strict host-wide-cap guarantee.”
- **DELIVERY-002-KG-15** `docs/ARCHITECTURE.md:391`: “Gate enforcement is not universal fail-closed coverage. Raw HTTP, LiteLLM, Bedrock and Vertex capture must not be mistaken for pre-spend admission; abandoned streams and fine-tuning cost have gaps.”
- **DELIVERY-002-KG-16** `docs/ARCHITECTURE.md:31`: “BUILT — Default-on registry connecting eligible adapter calls to shared coalescers. Registry keys include vendor/model/intent/reasoning/system hash, not horizon; unknown rates decline coalescing. Pre-enqueue failure can fall through; post-enqueue ownership is authoritative to avoid rebuying. Busy registry capacity is soft and Future waiting has no separate timeout.”
- **DELIVERY-002-KG-17** `docs/ARCHITECTURE.md:32`: “BUILT — Explicit storm submission plus default governed realtime and OpenAI/Anthropic batch executors, keyed collection and bounded polling. Optional durable batch executor adopts handles through the tracker; it is not the default and does not carry system/reasoning parameters.”
- **DELIVERY-002-KG-18** `docs/ARCHITECTURE.md:36`: “BUILT — Global/provider/lane concurrency, cross-process slots, RPM/TPM admission, learned limits, Retry-After and connection-window AIMD. Metered admission precedes slot acquisition; oversized token requests can incur debt instead of deadlocking. Infrastructure failure can visibly run ungoverned. Adapter management defaults on; vendor facade does not enable shedding.”
- **DELIVERY-002-KG-19** `docs/ARCHITECTURE.md:388`: “Durable queues, admission windows and whole-job planning are separate built mechanisms. Queue result truncation and mixed-contract whole-job grouping need explicit design attention.”

## Open Questions

None recorded.

## Traceability

**CONTRADICTS:** `tests/test_universal_admission.py:73–77` expects unlabelled adapter calls to bypass admission; `tests/test_dispatch_realtime_reserve.py:62–71` expects the default zero reserve to permit batch saturation. Partial coverage: `tests/test_rate_limit_selfcalibrate.py:47,62,83`, `tests/test_success_header_learning.py:74–85`, `tests/test_queue_planner_forecast.py:44`, `tests/test_dispatch_realtime_reserve.py:27`, `tests/test_incident_replay_storm.py:101–113`; `tests/test_queue_planner_offload.py:92` does not execute offload.

## Other Context

- **PROPOSED — deadline/coalescing policy:** Agentic coalescing and per-call deadline flush are design in flight, not established by FR-001 (docs/ARCHITECTURE.md:387). An impossible deadline must yield an explicit late or refused outcome; the choice is proposed.
- **Decided under owner delegation, 2026-12-11 — infrastructure errors:** Block if enforcement was required and otherwise warn and proceed; see SAFE-002. Cross-process propagation remains proposed.

The architecture claim at line 38 conflicts with `src/spendguard/manage/token_operations/lane_queue.py:234` and `tests/test_lane_queue_result_durability.py:35`, which store and retrieve full payloads; deployed behavior remains unverified.

- **DELIVERY-002-AS-sweep-outcome-and-bulk-exit** (owner 2026-12-15 12:45, 13:02, 15:06)
  - Given: A sweep is empty, partial, failed, or complete, its setup fails, a lane's failure reason changes, or a combined lane probe and bulk operation returns an error.
  - Then: CLI, API and MCP share the sweep outcome; deadline, setup and probe-resolution errors are UNREVIEWED with their evidence on CLI text, CLI JSON, API and MCP. The shared outcome preserves every cause of an UNREVIEWED result in order, including a probe-resolution failure followed by a failed health read and any health write failure; CLI text, CLI JSON, API and MCP expose those causes. A saved remedy survives only while its failure reason remains current. A bulk-estimate failure contributes an unreviewed cause alongside probe causes, with the shared outcome giving a measured failure precedence. Other nonzero bulk exits retain their specific refusal and input-error codes; otherwise the probe status is returned.
  - Proving tests: `tests/test_health_sweep_phase_contract.py`, `tests/test_mcp_health_deadline_partial.py`, `tests/test_reliability_failed_exit.py`, `tests/test_reliability_deadline_preserves_measurement.py`, `tests/test_lane_probe_exit_status.py`.
  - Owner 12:45: retain past records; 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.

- **DELIVERY-002-AS-provider-evidence-retention** (owner 2026-12-15 12:45, 13:02, 15:06)
  - Given: Provider errors contain CR, CRLF, invalid UTF-8, literal escape text, or distinct primary and alternate-lane errors across recovery polls.
  - Then: Executors capture bytes without newline translation and decode reversibly at the boundary, preserving the original bytes; stored evidence distinguishes escaped bytes from literal escape text and round-trips losslessly. Recovery retains distinct errors in order, bounds the retained count, reports omitted observations, and preserves the final error.
  - Proving tests: `tests/test_lane_executor_timeout_contract.py`, `tests/test_lane_refusal_error_retention.py`, `tests/test_lane_executor_decision_evidence.py`.
  - Owner 12:45: retain compact past records; 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.

### Reliability boundary and outcome contract

Owner 2026-12-15 12:45, 13:02 and 15:06: preserve observed causes, ship working behaviour and keep checks bounded. Recovery errors retain each distinct type and message once in encounter order and are rendered once. A failure collecting, planning or remediating one resource retains its cause and does not discard other resources. An unfinished remediation is UNREVIEWED with its timeout reason. Healthy probes with a configuration warning are WARN and exit zero; FAILED always exits nonzero. The displayed status and exit code derive from the same final outcome. Lane commands that report unsuccessful delegation, queue migration, purge, an unrunnable bulk estimate or a bakeoff without a winner exit nonzero. Proving tests: `tests/test_lane_probe_exit_status.py`, `tests/test_lane_status_collection_boundary.py`, `tests/test_reliability_exception_boundaries.py`, `tests/test_reliability_failed_exit.py`, `tests/test_reliability_provider_planning_boundaries.py`.

Owner 2026-12-15 12:45, 13:02 and 15:06: preserve each observed lane failure even when its worker misses the deadline; include the deadline as an unreviewed cause and report FAILED with partial results. Legacy rows without typed causes are UNREVIEWED. Doctor judge readiness and lane probe exits derive from the same causes as their displayed outcomes. A health collection exception remains a cause in JSON as well as text output. These checks retain bounded request paths and existing records.

An admitted lane failure records one classified row per attempt and returns a typed refusal carrying the lane evidence and retry timing. The refusal describes metered recovery only when it was attempted. A connection timeout wrapped in a transport exception is transient evidence, distinct from an expired caller deadline. These request-path operations remain bounded under the owner decisions above. Proving tests: `tests/test_adapter_admitted_lane_refusal.py`, `tests/test_lane_failure_evidence_classes.py`, `tests/test_lane_executor_failure_matrix.py`.

Categorical adjudication: when an allowed same-provider metered attempt also fails after an unknown lane failure, the formerly generic refusal becomes `LaneUnavailableRefusal` with `miss:unknown`. Its two decision records represent the earlier metered transition and the final refusal; the 18 call records in that probe are unchanged. The remaining regenerated classes distinguish execution paths rather than changing other previously recorded outcomes.
