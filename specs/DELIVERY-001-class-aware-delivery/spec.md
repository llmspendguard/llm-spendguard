# DELIVERY-001 — Class Aware Delivery

## Intent

**Status: DRAFT — collection decision specified; broader class-aware delivery remains open**


> *Class-aware delivery.* Only a TRANSIENT fault (transport / overloaded) retries — up to 10× on the durable queue; a DETERMINISTIC one (payload / refusal / unfunded / truncation / empty / schema) fails FAST; a deliberate spend refusal (**GATE_REFUSED**) and an unknown provider (**PREFLIGHT_UNMET**) are NEVER retried. Exhaustion is LOUD.

Source: INTENT.md:109–111.

## Decision

### Health observations and refusal evidence

Owner decisions 2026-12-15 12:45, 13:02 and 15:06 retain history, prioritize working behavior, and require bounded request paths. Health observations carry an ordered cause with its kind, source, reason and available exception details. One outcome derivation gives failure precedence, then unreviewed, then warning, then OK, and supplies the status, partial flag, exit code and label on every health surface. Timeouts and deadlines are unreviewed; they do not overwrite a probe's previously stored health. Refusals retain each cause and its applicable remedy, including typed substitute-lane causes and every distinct recovery error in observation order. Boundary exceptions become unreviewed evidence instead of escaping or disappearing.

OWNER DECISION, 2026-12-14: once a queue entry is finished, its result has been handed to its submitter and its outcome is recorded, the entry is deleted from the queue. An identical task submitted after that runs again; finished entries are not a result cache. Reuse is believed to be rare and must be counted so the belief is measured.

The queue holds pending, leased, and finished-but-uncollected work. A claim must be plain, serializable data containing the row ID and a distinct claim token for each submitter, including coalesced submitters. A bare row ID never acknowledges a claim. Collection requires an explicit acknowledgement after each submitter takes the result; reads never acknowledge. A repeated acknowledgement of the same token has no effect; the final claim removal records the outcome and deletes the body atomically. Rows predating claim tokens remain until the existing purge. Failed rows are never reused.

The common enqueue path uses two SQL statements per task; submission and reuse counters are derived at read time rather than updated on enqueue.

Queue collection acceptance criteria:

- **A:** Acknowledging a finished result or failure removes only the caller's claim token; the final removal records the outcome and deletes the row in one transaction. A failed transaction does neither. Synchronous submission acknowledges immediately before returning; a process crash after that commit can lose the in-process hand-off and a resubmission will run again. Proving tests: `tests/test_queue_collection_handoff.py::prove_queue_collection_handoff`, `tests/test_queue_handoff_boundary_proofs.py::prove_sync_acknowledgement_is_last`.
- **B:** One compact outcome record contains the id, intent, fingerprint, lane, model, disposition, failure reason, prompt and result byte counts, enqueue, finish and collection timestamps and submitters served, but no prompt, system or result text. No reference currently connects a queue row and a ledger call. Per-id status readers and failure-reason counts use the outcome record, retained and purged according to the existing retention policy. Proving tests: `tests/test_queue_collection_handoff.py::prove_queue_collection_handoff`, `tests/test_queue_collection_handoff.py::prove_queue_outcome_retention`.
- **C:** Duplicate suppression only coalesces with work still in the queue; an identical submission after collection executes again. Each enqueue matching an outcome increments a measurement visible alongside total enqueues. Proving tests: `tests/test_queue_collection_handoff.py::prove_sync_submit_collection`, `tests/test_queue_enqueue_counters.py::prove_queue_enqueue_counter_separation`.
- **D:** Uncollected finished rows remain intact until terminal retention expires; blocked prompts remain intact until blocked-prompt retention expires. Status peeks never collect. Proving tests: `tests/test_queue_collection_handoff.py::prove_queue_collection_handoff`, `tests/test_queue_claim_tokens.py::prove_queue_legacy_claim_retention`, `tests/test_queue_gate_consistency.py::test_queue_gate_consistency`.

Owner decision, 2026-12-15: retain gate-blocked prompts for the configurable `advisor.queue_blocked_retention_days` (default one day), then clear task and system while preserving the refusal record and timestamps. The `prompt_expired` state cannot be leased or reauthorized; attempts report `prompt expired; resubmit`. Finished rows past terminal retention leave the queue after their compact outcome is recorded in collection history, which has its own existing retention. Collection on acknowledgement remains unchanged.

The measured queue is dominated by bodies of blocked rows that will not run, while old finished rows also consume space. Removing those bodies and rows frees pages inside SQLite but does not shrink its file. The existing background queue manager reclaims space under the queue writer lock: above the configured free-page threshold it enables incremental auto-vacuum with one in-place VACUUM, then uses bounded incremental vacuum on subsequent passes, reporting pages freed. It never replaces the database file, because other processes may hold open connections. The full VACUUM uses the existing busy and deadline handling and runs outside request paths.

Later stages for the background owner: file compaction (`src/spendguard/manage/token_operations/lane_queue.py:1456`); migration of existing rows (`src/spendguard/manage/token_operations/lane_queue_collection.py:4`); expiry of uncollected results and retirement of aged blocked rows (`src/spendguard/manage/token_operations/lane_queue.py:1538`).

Open items: lease expiry could reclaim a still-running execution and cause a second worker to execute it (`src/spendguard/manage/token_operations/lane_queue.py:601`); the synchronous claim uses the queue default lease (`src/spendguard/manage/token_operations/lane_queue_collection.py:162`). The synchronous fast path does not check whether settlement succeeded before returning the provider result (`src/spendguard/manage/token_operations/lane_queue_collection.py:169`). Neither queue rows nor ledger calls carry the other's reference, so an outcome cannot identify its ledger row (`src/spendguard/manage/token_operations/lane_queue_collection.py:95`, `src/spendguard/manage/token_operations/lane_queue.py:1159`).

## Functional Requirements

- **DELIVERY-001-FR-01**: Durably retry transport and overload faults up to ten times; fail payload, refusal, unfunded, truncation, empty and schema faults fast. Unknown structured provider errors conservatively retry as transport faults. `GATE_REFUSED`, `PREFLIGHT_UNMET`, and canonical `DEADLINE_EXCEEDED` are nonretryable and non-ok; distinguish the latter from a retryable transport timeout. Exhaustion is loud. See SAFE-005 for deliberate-stop semantics.
- **DELIVERY-001-FR-02**: Record every attempt and terminal disposition, including kind, HTTP status, provider error, attempts and root-linked `retry_of`, on the queryable ledger (INTENT.md:59–65, 95–111).
- **DELIVERY-001-FR-03**: Preserve whole embedding inputs through chunking and provider rejection/recovery; account for each logical input (INTENT.md:124; docs/INCIDENTS.md:19–40).
- **DELIVERY-001-FR-04**: Each submitter has a distinct plain-data claim; a bare row ID cannot acknowledge it. Retain a finished result until every submitter collects; atomically record the outcome and delete the row on the last acknowledgement. Count finished reuse and submissions after collection.
- **DELIVERY-001-FR-05**: Per owner decision 2026-12-20 11:30, task execution times are estimates; one admission-time deadline permits a configured grace of 20–50% (default 30%) beyond the estimate. Record the estimate, elapsed execution time and whether completion was within the estimate, within grace or past grace. Past grace is a named, non-retryable outcome. Already-started work may still execute. The 2026-12-15 13:02 and 15:06 decisions require working behavior within time bounds.


## Acceptance Scenarios

- **DELIVERY-001-AS-13**
  - Given: Duplicate requests share in-flight queue work.
  - When: The worker settles and the submitters collect their results.
  - Then: One execution serves both, and the final acknowledgement records the outcome and deletes the entry.
  - Oracle: The executor is called once and both callers receive the result; the row remains until its final claim is acknowledged.
  - Entry point: `storm_submit.durable_batch_executor`
  - Proving test: `tests/test_queue_collection_handoff.py::prove_storm_waits_for_other_worker`
  - Core gate: yes
  - Reason: Each submitter must receive the shared result without executing the in-flight work twice.

- **DELIVERY-001-AS-14**
  - Given: A synchronous result has been handed off and acknowledged.
  - When: The identical task is submitted again.
  - Then: It executes again, and the resubmission counter increases.
  - Oracle: Two provider executions produce two separate collected outcomes.
  - Entry point: `lane_queue.submit`
  - Proving test: `tests/test_queue_collection_handoff.py::prove_sync_submit_collection`

- **DELIVERY-001-AS-15**
  - Given: A failed queue row is collected.
  - When: Queue status is read.
  - Then: Its failure reason remains countable.
  - Oracle: The status summary includes the collected outcome in the failure reason count.
  - Entry point: `lane_queue.queue_row_status`
  - Proving test: `tests/test_queue_collection_handoff.py::prove_queue_collection_handoff`

- **DELIVERY-001-AS-16**
  - Given: A submitter has a finished result and a claim serialized as JSON.
  - When: Another process acknowledges the deserialized claim.
  - Then: The claim is acknowledged and the outcome is recorded before the row is deleted.
  - Oracle: The queue row is absent and exactly its outcome remains.
  - Entry point: `lane_queue.acknowledge_collected_results`
  - Proving test: `tests/test_queue_claim_tokens.py::prove_queue_claim_json_process_roundtrip`

- **DELIVERY-001-AS-17**
  - Given: A finished row still has an outstanding claim.
  - When: A caller acknowledges only its bare row ID.
  - Then: The acknowledgement is refused and the result remains available.
  - Oracle: The refusal reason is `claim_token_required` and the original result remains readable.
  - Entry point: `lane_queue.acknowledge_collected_results`
  - Proving test: `tests/test_queue_claim_tokens.py::prove_bare_queue_id_refused_without_data_loss`


- **DELIVERY-001-AS-18**
  - Given: Two claims share a finished row and the first claim has been acknowledged.
  - When: The first acknowledgement is repeated, then the second is acknowledged.
  - Then: The repeat has no effect, and the last acknowledgement deletes the row and records one outcome.
  - Oracle: The result remains readable and no outcome exists after the repeat; the row is absent and one outcome exists after the second acknowledgement.
  - Entry point: `lane_queue.acknowledge_collected_results`
  - Proving test: `tests/test_queue_claim_tokens.py::prove_queue_claim_retry`

- **DELIVERY-001-AS-19**
  - Given: Two rows have distinct claims, and the first row has finished.
  - When: The second row's token is used to acknowledge the first.
  - Then: The foreign token is refused without changing or deleting the first row.
  - Oracle: The refusal is `foreign_claim_token`, the row is unchanged and its result remains readable, and no outcome exists.
  - Entry point: `lane_queue.acknowledge_collected_results`
  - Proving test: `tests/test_queue_claim_tokens.py::prove_queue_foreign_claim_refusal`


- **DELIVERY-001-AS-20**
  - Given: The queue is initialized and a new unique task takes the common enqueue path.
  - When: The task is enqueued and submission counters are read.
  - Then: Enqueue uses two task statements and the counters distinguish submissions and reuse.
  - Oracle: The traced task statements are the lookup and insert; counter values reflect distinct enqueue events and post-collection reuse.
  - Entry point: `lane_queue.enqueue_queue_claims`, `lane_queue.queue_depth`
  - Proving tests: `tests/test_queue_enqueue_counters.py::prove_queue_common_enqueue_statement_floor`, `tests/test_queue_enqueue_counters.py::prove_queue_enqueue_counter_separation`


- **DELIVERY-001-AS-21**
  - Given: A batch or whole-job manifest written before claim tokens contains bare row IDs.
  - When: Its finished results are collected.
  - Then: Every result is returned, and the rows remain for retention expiry.
  - Oracle: Each result matches its settled value and each queue row remains readable after collection.
  - Entry point: `lane_queue_collection.collect_queue_manifest_results`
  - Proving test: `tests/test_queue_claim_tokens.py::prove_queue_legacy_manifest_collection`

- **DELIVERY-001-AS-22**
  - Given: A manifest written by this branch contains claim dictionaries for finished rows.
  - When: Its results are collected.
  - Then: Every result is returned and each fully acknowledged row is deleted.
  - Oracle: Each result matches its settled value, each row is absent and its outcome exists.
  - Entry point: `lane_queue_collection.collect_queue_manifest_results`
  - Proving test: `tests/test_queue_claim_tokens.py::prove_queue_claim_manifest_collection`

## Known Gaps

- **DELIVERY-001-KG-01** `docs/ARCHITECTURE.md:14`: “PARTIAL — Typed facade, contracts, deadlines, transient retries, fan-out and model-serving discovery. A timed-out worker can finish and bill later; fan cost checks do not reserve all in-flight cost. `consensus` counts successful replies, not semantic agreement.”
- **DELIVERY-001-KG-02** `docs/ARCHITECTURE.md:30`: “PARTIAL — In-memory Future-based prospective queue. Cohorts flush at realtime budget, maximum wait, or idle gap; rolling reservations and pacing determine realtime versus Batch execution. Failed/missing keyed items alone retry; a batch submission failure is not bisected into repeated purchases. Bounded close warns about abandoned work. Coalescing is deterministic and has no per-call deadline/SLA flush.”
- **DELIVERY-001-KG-03** `docs/ARCHITECTURE.md:33`: “PARTIAL — Shared-horizon, urgency-aware whole-job planning and execution, priced budget checks, checkpointed realtime bulk delegation and persisted batch handles. Batch leg is OpenAI only; submission failure/unsupported vendors fall back to realtime with reporting. Per-intent grouping takes the first nonempty system/schema rather than partitioning heterogeneous contracts.”
- **DELIVERY-001-KG-04** `docs/ARCHITECTURE.md:38`: “PARTIAL — Separate SQLite durable lease queue: fingerprint deduplication, completed-result reuse, priority/deadline/retry/lease expiry, batch ownership and adoption, pause/recovery, archival purge and migration. Saturation parks without burning attempts. Predictive batch offload defaults off. Stored result JSON is capped at 4,000 bytes and can become unparsable, yielding an empty result.”
- **DELIVERY-001-KG-05** `docs/ARCHITECTURE.md:63`: “PARTIAL — Confirmed substitutes, load balancing, prompt adaptations, optional bandit routing and checkpointed bulk delegation. Bulk supports keyed results, schemas, governor capacity, pins, vision API calls, free-lane hedging and batch-on-miss. Caps are checked between chunks; in-flight chunks can overshoot. Empty confined arms widen defaults; estimate deduplicates identical inputs while fresh bulk execution does not. Checkpoint keys omit schema/reasoning/images.”
- **DELIVERY-001-KG-06** `docs/ARCHITECTURE.md:102`: “PARTIAL — Captured prompt/output samples, provider-history recovery, batch status and keyed OpenAI/Anthropic collection. Live oversized prompts are explicitly skipped; historical snippets may lack replayable system/schema evidence. `batch_status` is OpenAI-only.”
- **DELIVERY-001-KG-07** `docs/ARCHITECTURE.md:103`: “PARTIAL — Durable pre-submit manifests, lease IDs, orphan adoption and terminal completeness proofs, preventing accepted batch rebuy. Provider acceptance and local persistence are not atomic. Polling calls the OpenAI-only status helper even for Anthropic, leaving that path erroneous until expiry.”
- **DELIVERY-001-KG-08** `docs/ARCHITECTURE.md:207`: “PARTIAL — Stored-I/O A/B pilot/equivalence experiments and guarded OpenAI/Anthropic batch promotion. Realtime exceptions can be silently skipped; effort variants are internal rather than a public axis.”
- **DELIVERY-001-KG-09** `docs/ARCHITECTURE.md:235`: “PARTIAL — Replay reconstruction, aggregate mining and model recommendations from measured frontiers/cold priors. Reconstruction judges are realtime despite older batch prose; broad exception handling can swallow deliberate stops. Mining selects bounded aggregate insights.”
- **DELIVERY-001-KG-10** `docs/ARCHITECTURE.md:238`: “PARTIAL — History and optional estimate-caged mining/review/reconstruction orchestration. Stage failures print and skip, so final readiness is not proof all stages succeeded.”
- **DELIVERY-001-KG-11** `docs/ARCHITECTURE.md:358`: “PARTIAL — Stable ask/vision facade, budgetless estimate, priced-model preflight, vendor fan/first execution and durable vision delegation. Multiple models from the same vendor can collide in vendor-keyed result maps.”
- **DELIVERY-001-KG-12** `docs/ARCHITECTURE.md:361`: “PARTIAL — Cheap-to-strong verification ladder. Default verification is nonempty/JSON syntax, not semantic correctness; final output can still fail verification.”
- **DELIVERY-001-KG-13** `docs/ARCHITECTURE.md:362`: “PARTIAL — Relative escalation and confirmed zero-billable cancellation helpers; not wired as an active soft-deadline observer.”
- **DELIVERY-001-KG-14** `docs/ARCHITECTURE.md:31`: “BUILT — Default-on registry connecting eligible adapter calls to shared coalescers. Registry keys include vendor/model/intent/reasoning/system hash, not horizon; unknown rates decline coalescing. Pre-enqueue failure can fall through; post-enqueue ownership is authoritative to avoid rebuying. Busy registry capacity is soft and Future waiting has no separate timeout.”
- **DELIVERY-001-KG-15** `docs/ARCHITECTURE.md:32`: “BUILT — Explicit storm submission plus default governed realtime and OpenAI/Anthropic batch executors, keyed collection and bounded polling. Optional durable batch executor adopts handles through the tracker; it is not the default and does not carry system/reasoning parameters.”
- **DELIVERY-001-KG-16** `docs/ARCHITECTURE.md:388`: “Durable queues, admission windows and whole-job planning are separate built mechanisms. Queue result truncation and mixed-contract whole-job grouping need explicit design attention.”
- **DELIVERY-001-KG-17** `docs/ARCHITECTURE.md:389`: “Anthropic submit/collect exists, but whole-job batch execution is OpenAI-only and tracker polling is not provider-correct throughout. Optional durable storm execution is not default wiring.”
- **DELIVERY-001-KG-18** `docs/ARCHITECTURE.md:393`: “Bulk/checkpoint budgeting and schema/image/reasoning identity have the limitations listed above; timeout does not imply cancellation or zero bill.”
- **DELIVERY-001-KG-20** `src/spendguard/manage/token_operations/lane_queue_collection.py:169`: The synchronous path does not check `settle()` before treating its result as resolved. Lease expiry can also reclaim work still running (`src/spendguard/manage/token_operations/lane_queue.py:601`).
- **DELIVERY-001-KG-21** `src/spendguard/manage/token_operations/lane_queue_collection.py:95`: Queue outcomes have no ledger-call reference; no reverse queue-row reference is recorded by ledger calls.

## Open Questions

- **DELIVERY-001-OQ-01** How will existing rows without known claim ownership be migrated without discarding an uncollected result? `src/spendguard/manage/token_operations/lane_queue_collection.py:72`
- **DELIVERY-001-OQ-02** How will uncollected results expire and aged blocked rows retire without losing work? `src/spendguard/manage/token_operations/lane_queue.py:1538`
- **DELIVERY-001-OQ-03** When and how will the queue file be compacted? `src/spendguard/manage/token_operations/lane_queue.py:1456`
- **DELIVERY-001-OQ-04** How will the synchronous path handle an unsuccessful settlement without losing a result or executing in-flight work again? `src/spendguard/manage/token_operations/lane_queue_collection.py:169`
- **DELIVERY-001-OQ-05** How will queue rows and ledger calls be linked? `src/spendguard/manage/token_operations/lane_queue_collection.py:95`

## Traceability

Collection decision → FR-04 → AS-13–22 → `lane_queue.enqueue_queue_claims` creates claims, `lane_queue.acknowledge_collected_results` records hand-offs, `lane_queue.submit` returns synchronous results, and `storm_submit.durable_batch_executor` shares batch execution. C223 exposes status through `queue_row_status`; it is a registry record, not proof. The named tests above are the behavioral evidence.

**CONTRADICTS:** `tests/test_queue_class_aware_retry.py:60–64` and `tests/test_lane_queue_failure_classifier.py:16–20` require deadline retry. Partial coverage: `tests/test_queue_class_aware_retry.py:37–51,67–85`, `tests/test_queue_park_saturated.py:41–53`, `tests/test_batch_tracker.py:38–64`, `tests/test_vendor_call.py:239–250`; these do not prove the end-to-end scenarios.

## Other Context

The following earlier draft scenarios are outside the collection decision and remain deferred pending end-to-end proof. They are preserved for review and are not acceptance claims of this round.

- **DELIVERY-001-AS-01** (formerly AS-001 — UNPROVEN)
  - Given: Item A receives a schema failure.
  - When: Drain the queue.
  - Then: The deterministic failure is not retried.
  - Oracle: `lane_queue.drain` receives item A, whose provider returns schema failure: exactly one provider call, one failed disposition, no retry, and a forensic failure row.
  - Entry point: `lane_queue.drain`
  - Proving test: none yet

- **DELIVERY-001-AS-02** (formerly AS-transient — UNPROVEN)
  - Given: Item A times out on transport and B is overloaded; each then succeeds.
  - When: Drain the queue.
  - Then: Each transient fault is retried and both items succeed.
  - Oracle: With item A returning transport timeout then success, and B returning overload then success, `lane_queue.drain` sends each twice; both succeed and each retry row links to its own root. A transport timeout is distinct from canonical `DEADLINE_EXCEEDED`.
  - Entry point: `lane_queue.drain`
  - Proving test: none yet
  - Core gate: yes
  - Reason: Transient faults must retry for reliable delivery.

- **DELIVERY-001-AS-03** (formerly AS-exhaustion — UNPROVEN)
  - Given: Item A always has a transient fault.
  - When: Drain the queue through exhaustion.
  - Then: The retry boundary is enforced and exhaustion is loud.
  - Oracle: With item A always transient, drain reaches the configured ten-retry boundary, dispatches no further retries, records each attempt and loudly reports exhausted failure.
  - Entry point: `lane_queue.drain`
  - Proving test: none yet

- **DELIVERY-001-AS-04** (formerly AS-deterministic — UNPROVEN)
  - Given: Six items return payload, refusal, unfunded, truncation, empty and schema failures.
  - When: Drain the queue.
  - Then: All deterministic failures fail fast.
  - Oracle: For six separate items returning payload, refusal, unfunded, truncation, empty and schema failures, drain sends each once, records its specific failure, and schedules zero retries.
  - Entry point: `lane_queue.drain`
  - Proving test: none yet
  - Core gate: yes
  - Reason: Retrying deterministic failures violates the class-aware guarantee and wastes work.

- **DELIVERY-001-AS-05** (formerly AS-stops — UNPROVEN)
  - Given: Separate outcomes are `GATE_REFUSED`, `PREFLIGHT_UNMET`, and `DEADLINE_EXCEEDED`.
  - When: Drain the queue.
  - Then: Stops are non-ok and are not retried.
  - Oracle: For separate `GATE_REFUSED`, `PREFLIGHT_UNMET`, and `DEADLINE_EXCEEDED` outcomes, drain records each as non-ok, sends no retry, and halts the batch on a fan/queue stop; `.text` raises for gate and deadline stops.
  - Entry point: `lane_queue.drain`
  - Proving test: none yet

- **DELIVERY-001-AS-06** (formerly AS-unknown — UNPROVEN)
  - Given: The provider returns an unrecognized structured error.
  - When: Process the error through classifier, queue and ledger.
  - Then: The error is conservatively retried as transport.
  - Oracle: An unrecognized structured provider error flows through classifier, queue and ledger: one retry is scheduled as transport, and its row links to the original failure.
  - Entry point: `lane_queue.drain` (end-to-end classifier and ledger behavior remains unproven)
  - Proving test: none yet

- **DELIVERY-001-AS-07** (formerly AS-restart — UNPROVEN)
  - Given: Item A is enqueued and leased; its worker terminates before settlement and the lease expires.
  - When: Restart the queue drain.
  - Then: A is recovered and reaches its terminal disposition.
  - Oracle: Enqueue A, lease it, terminate the worker before settlement, expire the lease and restart `lane_queue.drain`: A is recovered once and reaches its recorded terminal disposition.
  - Entry point: `lane_queue.drain`
  - Proving test: none yet

- **DELIVERY-001-AS-08** (formerly AS-G38 — UNPROVEN)
  - Given: A fixture payload contains 5,000 characters and metadata.
  - When: Settle and retrieve the payload.
  - Then: The complete payload and metadata are retained.
  - Oracle: `lane_queue.settle` stores a fixture payload containing 5,000 characters and metadata; retrieval returns the exact original payload and metadata. Parking is covered by DELIVERY-002.
  - Entry point: `lane_queue.settle`
  - Proving test: none yet

- **DELIVERY-001-AS-09** (formerly AS-G103 — UNPROVEN)
  - Given: An accepted Anthropic manifest contains successful A and failed B.
  - When: Poll the manifest.
  - Then: Both outcomes are returned without another submission.
  - Oracle: `batch_tracker.poll` receives an already accepted Anthropic manifest {A,B}, with A successful and B failed: use Anthropic status, return exactly A success and B failure, and make zero additional submissions.
  - Entry point: `batch_tracker.poll`
  - Proving test: none yet

- **DELIVERY-001-AS-10** (formerly AS-G207 — UNPROVEN)
  - Given: A realtime experiment trial has a call that raises.
  - When: Process the trial.
  - Then: The failure is surfaced and recorded.
  - Oracle: `experiment.experiment` processes one realtime trial whose call raises: one failure is recorded and surfaced, with zero successful results for that trial.
  - Entry point: `experiment.experiment`
  - Proving test: none yet

- **DELIVERY-001-AS-11** (formerly AS-G238 — UNPROVEN)
  - Given: The first bootstrap stage receives a deliberate stop.
  - When: Run bootstrap.
  - Then: Later stages do not run and readiness is not claimed.
  - Oracle: `bootstrap.bootstrap` receives a deliberate stop in its first stage: report non-ok, invoke zero later stages, and do not report ready.
  - Entry point: `bootstrap.bootstrap`
  - Proving test: none yet

- **DELIVERY-001-AS-12** (formerly AS-embedding — UNPROVEN)
  - Given: Logical inputs A and B are submitted; the provider rejects A’s initial oversized request while B succeeds.
  - When: Recover the embedding batch.
  - Then: Both inputs are accounted for without dropping any part of A.
  - Oracle: `embeddings.embed_batch` processes logical inputs A and B; provider rejects A's initial oversized request while B succeeds. Recovery sends all of A via supported chunks, returns A and B exactly once, and records any unrecoverable part as a named failure rather than dropping input.
  - Entry point: `embeddings.embed_batch`
  - Proving test: none yet


The architecture claim at line 38 conflicts with `src/spendguard/manage/token_operations/lane_queue.py:234` and `tests/test_lane_queue_result_durability.py:35`, which store and retrieve full payloads; deployed behavior remains unverified.

Related but separate: semantic agreement and in-flight budget accounting are not consequences of FR-001; see SAFE-004 and DELIVERY-003.

Owner decision 2026-12-14: on the synchronous path the result is handed off in the caller's own process, and acknowledgement commits immediately before the function returns. If the process dies in that instant the caller is gone too; an identical task submitted after restart runs again, exactly the owner's rule for a task submitted after collection. An uncollected result still leaves by the existing retention expiry, unchanged from the merge-base.

Open pre-existing items:
- Bookkeeping instruction loss: merge-base `src/spendguard/generate/execution/adapters.py:1044`, `src/spendguard/manage/token_operations/lane_queue.py:1190`, `:556`, `:817`; branch `src/spendguard/generate/execution/adapters.py:1044`, `src/spendguard/manage/token_operations/lane_queue.py:1186`, `:568`, `:827`.
  1. Start an adapter call with system instruction X; `record_open` records its intent and task without X.
  2. Enqueue the same intent and task with no system, then run `dedup_pending_against_done` to fingerprint both NULL-system rows.
  3. Settle the X call: its result also settles the pending no-system row.
- `src/spendguard/manage/token_operations/lane_queue.py:649`: a call running longer than its lease can be reclaimed and leased to another worker; reproduce by holding a call past the lease and invoking `lease()` again before it settles.
- `src/spendguard/manage/token_operations/lane_queue_collection.py:177`: the synchronous path returns the produced result even when settlement fails or remains retryable; the merge-base also ignored `settle()`'s return. Such claims are not acknowledged here.


### Owner decision, 2026-12-14

Measure reuse to test the belief that it is rare. Resubmissions after collection are counted from new rows and matching earlier outcome records; claim joins record whether the row was in flight or finished in the existing claim write. Plain joins of an already-shared row are not recorded, so join and submission totals are lower bounds: the enqueue statement floor takes precedence over an extra counter write. Outcome retention currently limits how far back these counts can be established. If the exact resubmission measurement shows this is common, consider an exact-match result cache.

### Bulk fan execution, 2026-12-18

Owner decisions 2026-12-15 12:45, 13:02 and 15:06 retain historical records, drop unfinished work after 24 hours, and require efficient working behavior. A free-only fan may hedge across eligible free lanes; its coordinator budget accounts for the fallback schedule, and completed results are checkpointed at a timeout. Queue leases can be sized to a requested call timeout. The open lease-expiry issue above remains: a call can outlive that timeout, so this does not yet guarantee live ownership.

The fan uses a private clock and future coordination seam for deterministic deadline tests, keeping those controls off the public capability surface; the defaults retain real-time behavior. The fifty-row hedge proof freezes the outer coordinator clock while runnable workers finish and advances each hedge to its launch deadline without depending on scheduler speed. The coordinator deadline proof also controls the fan and hedge timers and verifies that two hung lanes produce the hedge coordinator timeout after both have started.

For metered fan calls, the per-task bound also supplies the SDK's per-read timeout. Owner decision 2026-12-20: Anthropic image calls use that timeout with a 60-second floor, built from the installed SDK's own HTTP transport rather than a foreign timeout type. The worker join waits at most the task deadline, then requests client closure synchronously and reports a named deadline outcome; neither the join nor close establishes a bound on a read that remains blocked after close, and closure or subsequent accounting can delay the caller. SDK or transport defaults may apply. Stream accounting retains usage observed before the read fails. This preserves working behavior under the owner's 2026-12-15 13:02 and 15:06 decisions.
### Health outcome evidence, 2026-12-20

Consistent with owner decisions 2026-12-15 12:45, 13:02 and 15:06, an empty set of health causes is UNREVIEWED and nonzero. Any unreviewed cause sets partial even when a failure determines FAILED. Legacy records with no observations receive an explicit unreviewed cause; reason order is preserved across surfaces.
