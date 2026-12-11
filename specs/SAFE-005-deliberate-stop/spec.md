# SAFE-005 — Deliberate Stop

**Status: DRAFT**

## Intent

> *A deliberate stop is never downgraded to a fail-open "keep going" or a fake success.* A spend refusal / deadline becomes a NON-RETRYABLE, non-ok outcome whose `.text` RAISES (GATE_REFUSED / DEADLINE_EXCEEDED) — recorded, never a silent retry or empty-read-as-success — and a fan/queue-level stop HALTS the batch.

Source: INTENT.md:133–135.

## Decision

No additional owner decision is recorded for this guarantee.

## Functional Requirements

- **SAFE-005-FR-01**: Record deliberate refusal or deadline as a non-retryable non-ok outcome whose text raises. A fan/queue-level stop halts that batch; a call-local failure alone is not automatically a batch-level stop. Already-started work may complete and bill.

## Acceptance Scenarios

All scenarios are **UNPROVEN** end to end; offline transport spies distinguish already-started work from new dispatch.

- **SAFE-005-AS-01** (FR-001; `vendor_call.call`): Inject a deliberate pre-dispatch refusal for request R. Expect one `GATE_REFUSED` row identifying R, `ok=false`, `.text` raises the refusal exception, one attempt, zero provider sends and zero retries.
  - Given: Inject a deliberate pre-dispatch refusal for request R.
  - When: Exercise `vendor_call.call`.
  - Then: The observed result matches the oracle.
  - Oracle: one `GATE_REFUSED` row identifying R, `ok=false`, `.text` raises the refusal exception, one attempt, zero provider sends and zero retries.
  - Entry point: `vendor_call.call`.
  - Proving test: none yet.
  - Core gate: yes
  - Reason: A deliberate gate refusal must be non-retryable and non-ok.
- **SAFE-005-AS-02** (FR-001; `lane_queue.submit` and `lane_queue.drain`): Inject `DEADLINE_EXCEEDED` for queued request R. Expect one deadline row identifying R, `ok=false`, `.text` raises the deadline exception, exactly one attempt and zero subsequent retry sends. Current code and tests contradict this expectation; see Traceability.
  - Given: Inject `DEADLINE_EXCEEDED` for queued request R.
  - When: Exercise `lane_queue.submit`.
  - Then: The observed result matches the oracle.
  - Oracle: one deadline row identifying R, `ok=false`, `.text` raises the deadline exception, exactly one attempt and zero subsequent retry sends. Current code and tests contradict this expectation; see Traceability.
  - Entry point: `lane_queue.submit`.
  - Proving test: none yet.
- **SAFE-005-AS-03** (FR-001; `vendor_call.fan_out`): With one job already started and two pending, inject a fan-level `GATE_REFUSED`. Expect one recorded non-ok refusal for the stopped batch, zero sends for the two pending jobs; the started job may finish and its eventual charge is recorded.
  - Given: With one job already started and two pending, inject a fan-level `GATE_REFUSED`.
  - When: Exercise `vendor_call.fan_out`.
  - Then: The observed result matches the oracle.
  - Oracle: one recorded non-ok refusal for the stopped batch, zero sends for the two pending jobs; the started job may finish and its eventual charge is recorded.
  - Entry point: `vendor_call.fan_out`.
  - Proving test: none yet.
- **SAFE-005-AS-04** (FR-001; `lane_queue.drain`): With one job started and two pending, inject a queue-level deadline stop. Expect one recorded `DEADLINE_EXCEEDED`, zero subsequent pending-job sends, and accounting for the started job if it finishes.
  - Given: With one job started and two pending, inject a queue-level deadline stop.
  - When: Exercise `lane_queue.drain`.
  - Then: The observed result matches the oracle.
  - Oracle: one recorded `DEADLINE_EXCEEDED`, zero subsequent pending-job sends, and accounting for the started job if it finishes.
  - Entry point: `lane_queue.drain`.
  - Proving test: none yet.
  - Core gate: yes
  - Reason: A queue-level stop must halt pending work while accounting for started work.
- **SAFE-005-AS-05** (FR-001; `vendor_call.fan_out`): A call-local refusal is recorded and returned non-ok without retry; absent a fan-level stop, an independent queued sibling may proceed exactly once. This does not establish a batch-stop policy for local failures.
  - Given: A call-local refusal is recorded and returned non-ok without retry; absent a fan-level stop, an independent queued sibling may proceed exactly once. This does not establish a batch-stop policy for local failures.
  - When: Exercise `vendor_call.fan_out`.
  - Then: The observed result matches the oracle.
  - Oracle: A call-local refusal is recorded and returned non-ok without retry; absent a fan-level stop, an independent queued sibling may proceed exactly once. This does not establish a batch-stop policy for local failures.
  - Entry point: `vendor_call.fan_out`.
  - Proving test: none yet.
- **SAFE-005-AS-06** (FR-001; `advisor` reconstruction): Inject `GATE_REFUSED` at the reconstruction call boundary; expect a surfaced non-ok refusal with one recorded attempt and no retry, rather than a swallowed exception. Batch halt is required only when the stop is elevated to the fan/queue level.
  - Given: Inject `GATE_REFUSED` at the reconstruction call boundary.
  - When: Exercise `advisor`.
  - Then: The observed result matches the oracle.
  - Oracle: a surfaced non-ok refusal with one recorded attempt and no retry, rather than a swallowed exception. Batch halt is required only when the stop is elevated to the fan/queue level.
  - Entry point: `advisor`.
  - Proving test: none yet.
- **SAFE-005-AS-07** (FR-001; bootstrap caller): Inject a deliberate refusal during the bootstrap call; expect one recorded refusal and no next work dispatch. Infrastructure errors that are not deliberate stops have their own policy in SAFE-002.
  - Given: Inject a deliberate refusal during the bootstrap call.
  - When: Exercise `bootstrap caller`.
  - Then: The observed result matches the oracle.
  - Oracle: one recorded refusal and no next work dispatch. Infrastructure errors that are not deliberate stops have their own policy in SAFE-002.
  - Entry point: `bootstrap caller`.
  - Proving test: none yet.

Consensus and fan budget accounting belong to SAFE-004; heterogeneous contract delivery and queue result storage belong to DELIVERY-001. They are not evidence for a deliberate-stop oracle.

## Known Gaps

Table columns: | Architecture | Quoted status and gap |


- **SAFE-005-KG-01** | docs/ARCHITECTURE.md:14 `vendor_call` | PARTIAL — Typed facade, contracts, deadlines, transient retries, fan-out and model-serving discovery. A timed-out worker can finish and bill later; fan cost checks do not reserve all in-flight cost. `consensus` counts successful replies, not semantic agreement. |
- **SAFE-005-KG-02** | docs/ARCHITECTURE.md:33 `whole_job` | PARTIAL — Shared-horizon, urgency-aware whole-job planning and execution, priced budget checks, checkpointed realtime bulk delegation and persisted batch handles. Batch leg is OpenAI only; submission failure/unsupported vendors fall back to realtime with reporting. Per-intent grouping takes the first nonempty system/schema rather than partitioning heterogeneous contracts. |
- **SAFE-005-KG-03** | docs/ARCHITECTURE.md:38 `lane_queue` | PARTIAL — Separate SQLite durable lease queue: fingerprint deduplication, completed-result reuse, priority/deadline/retry/lease expiry, batch ownership and adoption, pause/recovery, archival purge and migration. Saturation parks without burning attempts. Predictive batch offload defaults off. Stored result JSON is capped at 4,000 bytes and can become unparsable, yielding an empty result. |
- **SAFE-005-KG-04** | docs/ARCHITECTURE.md:235 `advisor` | PARTIAL — Replay reconstruction, aggregate mining and model recommendations from measured frontiers/cold priors. Reconstruction judges are realtime despite older batch prose; broad exception handling can swallow deliberate stops. Mining selects bounded aggregate insights. |

- **SAFE-005-KG-05** | `docs/ARCHITECTURE.md:30` | “PARTIAL — In-memory Future-based prospective queue. Cohorts flush at realtime budget, maximum wait, or idle gap; rolling reservations and pacing determine realtime versus Batch execution. Failed/missing keyed items alone retry; a batch submission failure is not bisected into repeated purchases. Bounded close warns about abandoned work. Coalescing is deterministic and has no per-call deadline/SLA flush.” |
- **SAFE-005-KG-06** | `docs/ARCHITECTURE.md:37` | “PARTIAL — SQLite cross-process second/minute request/token reservations and deadlines; oversized requests run alone. Some SQLite infrastructure errors fail open. This is admission accounting, not durable job ownership.” |
- **SAFE-005-KG-07** | `docs/ARCHITECTURE.md:207` | “PARTIAL — Stored-I/O A/B pilot/equivalence experiments and guarded OpenAI/Anthropic batch promotion. Realtime exceptions can be silently skipped; effort variants are internal rather than a public axis.” |
- **SAFE-005-KG-08** | `docs/ARCHITECTURE.md:238` | “PARTIAL — History and optional estimate-caged mining/review/reconstruction orchestration. Stage failures print and skip, so final readiness is not proof all stages succeeded.” |
- **SAFE-005-KG-09** | `docs/ARCHITECTURE.md:362` | “PARTIAL — Relative escalation and confirmed zero-billable cancellation helpers; not wired as an active soft-deadline observer.” |
- **SAFE-005-KG-10** | `docs/ARCHITECTURE.md:393` | “Bulk/checkpoint budgeting and schema/image/reasoning identity have the limitations listed above; timeout does not imply cancellation or zero bill.” |
- **SAFE-005-KG-11** | `docs/ARCHITECTURE.md:394` | “Semantic pricing-name mapping is a stub; semantic freeform insight validation and residual LLM retag execution remain absent. Soft-deadline cancellation/escalation helpers are not integrated into an active observer.” |

## Open Questions

## Traceability

**CONTRADICTED deadline behavior:** `src/spendguard/generate/execution/execution_accessors.py:78` includes `DEADLINE_EXCEEDED` in `RETRYABLE`; `tests/test_queue_class_aware_retry.py:60–64` expects ten deadline attempts and `tests/test_lane_queue_failure_classifier.py:16–20` expects retryability. Partial evidence: `tests/test_gate_refusal_not_retryable.py:23–35,47–54` checks refusal taxonomy and constructed `.text`; `tests/test_queue_class_aware_retry.py:67–71` checks one-attempt refusal; `tests/test_lane_cli_refusal_estimate_regression.py:33–71` checks partial CLI progress and resume. None proves the fan-level or queue-level stop. Architecture lines 207 and 238 describe demonstrated swallowing/skipping; lines 30, 37 and 362 describe deadline/admission boundary risks, not proof that every deliberate deadline is swallowed.

## Other Context

### Located cross-check findings

- FR-001: deadline retry code and tests contradict promise; see AS-002 and Traceability.
- Old G14/G33/G38: unrelated guarantees mapped to stop; see scenario ownership.
- FR-001: missing refusal, deadline, accessor, ledger and dispatch examples; see AS-001–007.
- FR-001: batch-level stop scope overstated; see revised FR-001 and AS-005.
- KNOWN GAP: swallowed exceptions and deadline boundaries omitted; see cited rows.
- Traceability: partial refusal and resume tests omitted; see Traceability.
- Decision and cross-spec mappings: no additional owner decision; see Decision and scenario ownership.

