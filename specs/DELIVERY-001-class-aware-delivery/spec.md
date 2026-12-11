# DELIVERY-001 — Class Aware Delivery

## Intent

**Status: DRAFT**


> *Class-aware delivery.* Only a TRANSIENT fault (transport / overloaded) retries — up to 10× on the durable queue; a DETERMINISTIC one (payload / refusal / unfunded / truncation / empty / schema) fails FAST; a deliberate spend refusal (**GATE_REFUSED**) and an unknown provider (**PREFLIGHT_UNMET**) are NEVER retried. Exhaustion is LOUD.

Source: INTENT.md:109–111.

## Decision

No additional owner decision is recorded for this guarantee.

## Functional Requirements

- **DELIVERY-001-FR-01**: Durably retry transport and overload faults up to ten times; fail payload, refusal, unfunded, truncation, empty and schema faults fast. Unknown structured provider errors conservatively retry as transport faults. `GATE_REFUSED`, `PREFLIGHT_UNMET`, and canonical `DEADLINE_EXCEEDED` are nonretryable and non-ok; distinguish the latter from a retryable transport timeout. Exhaustion is loud. See SAFE-005 for deliberate-stop semantics.
- **DELIVERY-001-FR-02**: Record every attempt and terminal disposition, including kind, HTTP status, provider error, attempts and root-linked `retry_of`, on the queryable ledger (INTENT.md:59–65, 95–111).
- **DELIVERY-001-FR-03**: Preserve whole embedding inputs through chunking and provider rejection/recovery; account for each logical input (INTENT.md:124; docs/INCIDENTS.md:19–40).


## Acceptance Scenarios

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

## Open Questions

None recorded.

## Traceability

**CONTRADICTS:** `tests/test_queue_class_aware_retry.py:60–64` and `tests/test_lane_queue_failure_classifier.py:16–20` require deadline retry. Partial coverage: `tests/test_queue_class_aware_retry.py:37–51,67–85`, `tests/test_queue_park_saturated.py:41–53`, `tests/test_batch_tracker.py:38–64`, `tests/test_vendor_call.py:239–250`; these do not prove the end-to-end scenarios.

## Other Context

The architecture claim at line 38 conflicts with `src/spendguard/manage/token_operations/lane_queue.py:234` and `tests/test_lane_queue_result_durability.py:35`, which store and retrieve full payloads; deployed behavior remains unverified.

Related but separate: semantic agreement and in-flight budget accounting are not consequences of FR-001; see SAFE-004 and DELIVERY-003.
