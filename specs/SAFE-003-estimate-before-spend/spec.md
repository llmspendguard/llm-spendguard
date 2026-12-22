# SAFE-003 — Estimate Before Spend

**Status: DRAFT**

## Intent

> *Estimate before spend* (a separate $0 estimate on every paid batch; a projection over the cap REFUSES) · *never hardcode a price* (only `pricing.py` / the generated `prices.json`).

Source: INTENT.md:104–105.

## Decision

**Owner decisions, 2026-12-11:** refuse unknown-price paid batches; a single call may run but must be recorded UNPRICED, never $0. Refresh provider/model prices and availability, first fixing sync so measured facts are preserved; estimate paid re-verification before asking the owner. A whole job without a budget runs after its estimate is shown. Owner confirmation also requires estimates to use effective effort. See TRUTH-004 and DELIVERY-003.

## Functional Requirements

Owner 2026-12-12 (ledger time comparisons use an integer UTC-ms generated column) and 2026-12-21 07:04 (keep eval history per intent). New history tables project UTC epoch timestamps to integer virtual UTC milliseconds for ordering. Legacy tables retain their numeric UTC epoch ordering and existing indexes without a request-path migration.

Owner 2026-12-15 12:45, 13:02 and 15:06: eval judge admission reads the same recorded lane readiness as lane status. When that observation is stale or unmeasured, refresh the needed lane with a bounded probe before deciding admission; continue to enforce its health, authentication, cooling and plan gates.

Owner 2026-12-15 12:45 and 13:02: preserve records and ship working behavior; 15:06: complete efficiency work within time bounds. Comprehend must expose the existing bulk gate's separate estimate and sample/evaluation flow, and bind its reusable signature to the normalized question and prompt template.
The judge selected for a comprehend evaluation must also be forwarded to the subsequent dispatch, so the same judge-bound signature can authorize that run.

Owner 2026-12-15 12:45, 13:02 and 15:06: doctor reads bounded recorded lane observations, retaining the latest event regardless of age. A latest failure is NOT READY with its recorded reason and timestamp (or an unknown-time label); stale failures are marked stale. A stale success is NOT READY and identified as stale. Only an absent observation is reported as not checked; an unavailable store is reported as unavailable.
The advisor judge's shipped default is read from the model catalog for configuration help and compaction advice, while configured overrides retain precedence.

- **SAFE-003-FR-01**: Each paid batch has a separate zero-spend estimate and projections above the applicable cap are refused; prices come from the pricing authority.

  Batch submission and the upload gate use the same per-row estimate, selecting generation or embeddings by the declared endpoint and catalog model kind. Responses input includes instructions and input; its output budget uses the requested maximum or the model output cap. Unknown endpoints are refused by name. Owner 2026-12-15 12:45, 13:02 and 15:06: retain records, ship working behavior and complete efficiency work within time bounds.

- **SAFE-003-FR-02**: Estimate execution dispatch cardinality and effective reasoning/output behavior (`INTENT.md:121–128`; owner confirmation, 2026-12-11).

- **SAFE-003-FR-03**: Project bulk lane calls using configured concurrency; unknown quota headroom alone does not refuse admission, regardless of fan size. Runtime completion and health can change the eventual allocation, so this projection is not a guarantee. Owner 2026-12-15 12:45, 13:02, and 15:06: retain records, ship working behavior, and complete efficiency work within time bounds. Regression: `tests/test_unknown_quota_fan_capacity.py`.

  Persisted provider readings are usable through the exact `lanes.headroom_max_usable_age_hours` boundary (default 3 hours), but not after it, before their timestamp, or at or after their reset. Each quota window is assessed independently and the lowest remaining usable window governs; older snapshots with only a collapsed reading remain readable. Invalid or unreadable readings are unknown, and prompt-metered reservation falls back to the declared budget and own-call count. A future-dated snapshot requires refresh. Request-path decisions never fetch provider data, and do not count ledger calls when a usable reading exists. A fan assesses each lane once against one snapshot and uses that same result in its explanations. Economics and refusals identify the evidence and policy; tier exclusions name the configured lane models. Regression: `tests/test_lane_economics_prompts.py`.

- **SAFE-003-FR-04**: Image input estimates identify the published or measured rule and its source for the provider, canonical model, detail, and dimensions. An absent rule or dimensions beyond a measured range are unruled and follow the unpriceable-call admission policy. Images whose dimensions are unknown, including provider file references, are unruled: refuse budget-capped requests and name the file reference; otherwise warn and show the configured unknown-dimensions fallback estimate. Responses batches and Anthropic streams use the same image admission rules as realtime calls. A measured rule can be authored only when it reproduces every supplied measurement. Owner 2026-12-15 12:45, 13:02, and 15:06: retain records, ship working behavior, and complete efficiency work within time bounds.

  Batch estimates count Responses input as generation, apply each request's own model to context-window checks, image rules and prices, and include image-only input in the caller's cap. Mixed-model batches are not calibrated using only the first model. Regression: `tests/test_mixed_batch_model_windows.py`. For an uncapped file-image batch, the warned fallback also follows normal provisional batch accounting. Regression: `tests/test_file_image_reference_admission.py`.

  TypeSafe's published regional multiplier is recorded in the catalogue, but runtime pricing has no regional input. Applying it requires a region-aware price selection before cost calculation; until then regional estimates remain a known gap.
- **SAFE-003-FR-05**: A lane eval uses the explicit `--eval-model` or `gate.eval_model`, otherwise the catalog default. Doctor reports the effective judge's recorded lane state and age without probing; stale, malformed or non-ready records are red. An absent observation is a warning, exits zero, and directs the operator to `spendguard lanes --probe`. A recorded success is ready only when its boolean is true and its age is within the lane-health freshness window. The latest timestamped probe or health event decides, including successful sweeps and event-auth failures. With no recorded event in an absent or empty store and no probe cache, doctor reports not checked as WARN, with pinning candidates. A present but unreadable or corrupt health store is NOT READY and reports health store unreadable with the error. A recorded failure, dated, undated or stale, remains NOT READY; a missing or malformed timestamp is reported as time unknown and cannot be superseded by a timestamped success. A recorded success is ready only while fresh; a stale success is NOT READY. An interrupted catalog transaction reports not checked: catalog pending recovery and leaves the catalog and journal untouched. Candidate models exclude unserved and cooling models and identify each exclusion in the refusal. Doctor and refusal health reads use bounded keyed lookups for the relevant resources; retained historical rows do not expand request-path reads. An admission refusal includes the same candidates. Recorded readiness is historical evidence, not a live admission guarantee. Owner 2026-12-15 12:45, 13:02, and 15:06: retain records, ship working behavior, and complete efficiency work within time bounds.

- **SAFE-003-FR-06**: A bulk sample has separate admission and execution budgets: admission reflects the number of waves at recorded or configured lane concurrency, while each execution budget starts at actual admission. A call that never obtains admission reports `dispatch_saturated` with the admission bound; execution failures remain distinct, including failed reacquisition. The gate reports counts of sample failures, evaluates only returned text when enough replies ran, and never describes a transport or timeout failure as a contract mismatch. A pinned work signature binds the pinned model and effort, rather than unreachable pool arms, and accepts a stored passing legacy signature for the same work. Settlement callbacks have a finite task-derived bound. Admission-aware broker clients negotiate support before sending extended fields; older brokers remain available for legacy requests, while admission-aware requests are refused without execution. A broker connection lost after admission returns `broker_connection_lost_after_admission` and is never replayed because the request has no identity to prevent double billing. Owner 2026-12-15 12:45, 13:02, and 15:06: retain records, ship working behavior, and complete efficiency work within time bounds.

An eval distinguishes a passing verdict, a failing verdict, and a judge that could not run. The last refuses admission, retains its cause without inventing a score, and cannot prevent a retry. Every eval run retains its intent, signature, judge, bar, outcome, score, cause and sample coverage in append-only history readable by intent and signature. Owner 2026-12-21 07:04: fix the gate eval defects found in Honestreview's CI (a judge that could not run was reported as a failed verdict; no eval history per intent).

Default-judge catalog lookup is read-only on every request path. An interrupted transaction is reported for the background owner to recover; a request never performs recovery. Owner 2026-12-15 12:45, 13:02, and 15:06.

An undated or malformed-timestamp failure from either the probe cache or health records takes precedence over a dated success from the other source; a health failure's recorded reason is retained. Probe records do not contain a failure reason. Owner 2026-12-15 12:45, 13:02, and 15:06.

## Acceptance Scenarios

All scenarios are **UNPROVEN**. Fixture rates below are injected into the authoritative pricing source, not product prices; all estimate stages perform zero provider sends.

- **SAFE-003-AS-01** (FR-001; `submit.submit_chat_tasks`): Three requests, each 100 input and projected 50 output tokens, at fixture batch rates $0.001/input and $0.002/output token, yield a separate estimate of $0.60 and zero provider sends; under a $1 cap a later authorized submission sends one batch.
  - Given: Three requests, each 100 input and projected 50 output tokens, at fixture batch rates $0.001/input and $0.002/output token, yield a separate estimate of $0.60 and zero provider sends; under a $1 cap a later authorized submission sends one batch.
  - When: Exercise `submit.submit_chat_tasks`.
  - Then: The observed result matches the oracle.
  - Oracle: Three requests, each 100 input and projected 50 output tokens, at fixture batch rates $0.001/input and $0.002/output token, yield a separate estimate of $0.60 and zero provider sends; under a $1 cap a later authorized submission sends one batch.
  - Entry point: `submit.submit_chat_tasks`.
  - Proving test: none yet.
  - Core gate: yes
  - Reason: A paid batch needs a separate zero-send estimate before submission.
- **SAFE-003-AS-02** (FR-001; `submit.submit_chat_tasks`): The same $0.60 projection with a binding $0.50 cap and no explicit override refuses with zero provider sends. The existing explicit override is a separate policy; this scenario does not silently authorize it.
  - Given: The same $0.60 projection with a binding $0.50 cap and no explicit override refuses with zero provider sends. The existing explicit override is a separate policy; this scenario does not silently authorize it.
  - When: Exercise `submit.submit_chat_tasks`.
  - Then: The observed result matches the oracle.
  - Oracle: The same $0.60 projection with a binding $0.50 cap and no explicit override refuses with zero provider sends. The existing explicit override is a separate policy; this scenario does not silently authorize it.
  - Entry point: `submit.submit_chat_tasks`.
  - Proving test: none yet.
  - Core gate: yes
  - Reason: The applicable cap must refuse an over-budget batch before sending.
- **SAFE-003-AS-03** (FR-001; `submit.submit_message_batch`): With missing authoritative model price, expect a named unknown-price diagnostic and zero batch submissions.
  - Given: With missing authoritative model price.
  - When: Exercise `submit.submit_message_batch`.
  - Then: The observed result matches the oracle.
  - Oracle: a named unknown-price diagnostic and zero batch submissions.
  - Entry point: `submit.submit_message_batch`.
  - Proving test: none yet.
- **SAFE-003-AS-04** (owner decision; `adapters.call`): With an unknown-price single call, expect one UNPRICED ledger record, not a $0 charge.
  - Given: With an unknown-price single call.
  - When: Exercise `adapters.call`.
  - Then: The observed result matches the oracle.
  - Oracle: one UNPRICED ledger record, not a $0 charge.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **SAFE-003-AS-05** (FR-002; `lane_balance.bulk_delegate`): Three identical logical inputs with reuse enabled are estimated as one dispatch and execute once; with reuse bypassed, estimate and execute three dispatches. For $0.20 per dispatch, projections are respectively $0.20 and $0.60. Execution and estimate must agree on the applicable reuse policy.
  - Given: Three identical logical inputs with reuse enabled are estimated as one dispatch and execute once; with reuse bypassed, estimate and execute three dispatches. For $0.20 per dispatch, projections are respectively $0.20 and $0.60. Execution and estimate must agree on the applicable reuse policy.
  - When: Exercise `lane_balance.bulk_delegate`.
  - Then: The observed result matches the oracle.
  - Oracle: Three identical logical inputs with reuse enabled are estimated as one dispatch and execute once; with reuse bypassed, estimate and execute three dispatches. For $0.20 per dispatch, projections are respectively $0.20 and $0.60. Execution and estimate must agree on the applicable reuse policy.
  - Entry point: `lane_balance.bulk_delegate`.
  - Proving test: none yet.
- **SAFE-003-AS-06** (FR-002; `submit.submit_chat_tasks`): A warm fixture measured output of 200 tokens at $0.002/output token produces $0.40 output projection per request; retain that measured basis in the estimate.
  - Given: A warm fixture measured output of 200 tokens at $0.002/output token produces $0.40 output projection per request; retain that measured basis in the estimate.
  - When: Exercise `submit.submit_chat_tasks`.
  - Then: The observed result matches the oracle.
  - Oracle: A warm fixture measured output of 200 tokens at $0.002/output token produces $0.40 output projection per request; retain that measured basis in the estimate.
  - Entry point: `submit.submit_chat_tasks`.
  - Proving test: none yet.
- **SAFE-003-AS-07** (FR-002; `submit.submit_chat_tasks`): With no measurements, fixture cold reasoning basis 300 output tokens, translated effective effort `medium`, and $0.002/output token, expect $0.60 output projection per request and `medium` as its basis. A caller request of `max_tokens=100` must not replace the authoritative published send ceiling of 1000; projection and ceiling are distinct values.
  - Given: With no measurements, fixture cold reasoning basis 300 output tokens, translated effective effort `medium`, and $0.002/output token.
  - When: Exercise `submit.submit_chat_tasks`.
  - Then: The observed result matches the oracle.
  - Oracle: $0.60 output projection per request and `medium` as its basis. A caller request of `max_tokens=100` must not replace the authoritative published send ceiling of 1000; projection and ceiling are distinct values.
  - Entry point: `submit.submit_chat_tasks`.
  - Proving test: none yet.
- **SAFE-003-AS-08** — PROPOSED (FR-001; `spendguard stability`): For a paid trial with fixture projection $0.60 and no prior estimate, the separate estimate appears before the first provider send; expect zero sends during estimation.
  - Given: For a paid trial with fixture projection $0.60 and no prior estimate, the separate estimate appears before the first provider send.
  - When: Exercise `spendguard stability`.
  - Then: The observed result matches the oracle.
  - Oracle: zero sends during estimation.
  - Entry point: `spendguard stability`.
  - Proving test: none yet.
- **SAFE-003-AS-09** — PROPOSED (FR-001; `spendguard compare`): For a paid comparison with fixture projection $0.60, a separate zero-send estimate precedes any authorized send.
  - Given: For a paid comparison with fixture projection $0.60, a separate zero-send estimate precedes any authorized send.
  - When: Exercise `spendguard compare`.
  - Then: The observed result matches the oracle.
  - Oracle: For a paid comparison with fixture projection $0.60, a separate zero-send estimate precedes any authorized send.
  - Entry point: `spendguard compare`.
  - Proving test: none yet.
- **SAFE-003-AS-10** — PROPOSED (FR-001; MCP `spendguard_vision`): For a paid batch workflow with fixture projection $0.60, show that estimate with zero sends before any paid submission. Image-cache identity is governed separately, not proven by estimation.
  - Given: For a paid batch workflow with fixture projection $0.60, show that estimate with zero sends before any paid submission. Image-cache identity is governed separately, not proven by estimation.
  - When: Exercise `spendguard_vision`.
  - Then: The observed result matches the oracle.
  - Oracle: For a paid batch workflow with fixture projection $0.60, show that estimate with zero sends before any paid submission. Image-cache identity is governed separately, not proven by estimation.
  - Entry point: `spendguard_vision`.
  - Proving test: none yet.

Contract preservation belongs to DELIVERY-001, running reservations to SAFE-004, whole evidence to its own guarantee, and gate failures to SAFE-002 (whose internal-error policy is decided). The scope of paid logical fan-outs and diagnostics and explicit cap overrides remains open; the listed paid trial and comparison scenarios are proposed extensions where not established as batches.

## Known Gaps

Table columns: | Architecture | Quoted status and gap |


- **SAFE-003-KG-01** | docs/ARCHITECTURE.md:33 `whole_job` | PARTIAL — Shared-horizon, urgency-aware whole-job planning and execution, priced budget checks, checkpointed realtime bulk delegation and persisted batch handles. Batch leg is OpenAI only; submission failure/unsupported vendors fall back to realtime with reporting. Per-intent grouping takes the first nonempty system/schema rather than partitioning heterogeneous contracts. |
- **SAFE-003-KG-02** | docs/ARCHITECTURE.md:63 `lane_balance` | PARTIAL — Confirmed substitutes, load balancing, prompt adaptations, optional bandit routing and checkpointed bulk delegation. Bulk supports keyed results, schemas, governor capacity, pins, vision API calls, free-lane hedging and batch-on-miss. Caps are checked between chunks; in-flight chunks can overshoot. Empty confined arms widen defaults; estimate deduplicates identical inputs while fresh bulk execution does not. Checkpoint keys omit schema/reasoning/images. |
- **SAFE-003-KG-03** | docs/ARCHITECTURE.md:105 `bulkgate` | PARTIAL — Fresh estimate/test/eval evidence tied to contract and data signatures, realtime checks, latency/output learning and runaway checks. Default mode warns rather than blocks. Evaluation clips evidence to its first 12,000 characters with notice, so is not whole-evidence judging. |
- **SAFE-003-KG-04** | docs/ARCHITECTURE.md:143 `gate` | PARTIAL — SDK interception for OpenAI/Anthropic realtime, Responses, embeddings, batches and streaming, plus budgets, explicit refusals, external-cost gate and accepted-batch booking. Incidental errors can fail open. `require()` proves at least one patch when SDKs are present, not every surface; no installed SDK passes vacuously. Unknown prices are loudly recorded as unpriced zero, not invented. Abandoned streams and fine-tuning training cost are not fully captured. |
- **SAFE-003-KG-05** | docs/ARCHITECTURE.md:187 `pricing` | PARTIAL — Layered curated/user/synced pricing, provenance, normalization, token/unit/batch cost, catalog/live/learned ceilings and freshness checks. Unknown cost produces zero plus explicit unpriced tracking. Automatic semantic catalog mapping is a STUB returning None. |
- **SAFE-003-KG-06** | docs/ARCHITECTURE.md:212 `stability` | PARTIAL — Repeated-label consistency measurement including errors; not semantic answer quality. CLI has no separate mandatory estimate stage. |
- **SAFE-003-KG-07** | docs/ARCHITECTURE.md:357 `mcp_server` | PARTIAL — Stdio JSON-RPC and threaded HTTP MCP, client registration and 23 tools. Some tools can spend without mandatory budget staging; vision cache keys use path strings rather than image bytes and can become stale after file replacement. |
- **SAFE-003-KG-08** | docs/ARCHITECTURE.md:360 `compare` | PARTIAL — Immediate paid comparison command with no separate local estimate stage. |

- **SAFE-003-KG-09** | `docs/ARCHITECTURE.md:14` | “PARTIAL — Typed facade, contracts, deadlines, transient retries, fan-out and model-serving discovery. A timed-out worker can finish and bill later; fan cost checks do not reserve all in-flight cost. `consensus` counts successful replies, not semantic agreement.” |
- **SAFE-003-KG-10** | `docs/ARCHITECTURE.md:95` | “`guarded_submit` estimates first, refuses a count above `request_cap` (default 25,000), enforces `cap_dollars`, and refuses a projection above `expected_cost * overrun_tolerance`; the default tolerance is 1.2 (20% over expected; `src/spendguard/generate/execution/submit.py:112`). Its estimate-only path (`submit=False`) checks and writes an audit without submitting; normal submission also applies resilience checks and a live first-request preflight, which can itself bill. Accepted-batch booking is deferred until provider acceptance (`src/spendguard/generate/execution/submit.py:355`). Use separate estimate and approval stages before execution.” |
- **SAFE-003-KG-11** | `docs/ARCHITECTURE.md:97` | “Pass a **measured per-request** `avg_out_tokens` to override output projection; a ceiling is a worst-case send limit, not evidence of typical output. The estimate reports both output and token-count bases, so inspect them before approving. Without tiktoken, the local counter warns about its `len(text)/4` approximation and recommends installing tiktoken in the gated venv before trusting a batch estimate (`src/spendguard/generate/execution/submit.py:79`). Provider-aware counting also exposes proxy/normalization bases: calibrate provider factors where appropriate rather than treating a character estimate as exact (`src/spendguard/generate/execution/submit.py:95`, `src/spendguard/analyze/cost_estimation/provider_tokens.py:183`, `src/spendguard/analyze/cost_estimation/content_tokens.py:317`). This does not imply that every estimator uses `max_tokens` or that every estimate is conservative.” |
- **SAFE-003-KG-12** | `docs/ARCHITECTURE.md:158` | “Ledger connections use WAL and thread-local pooling. Cross-connection work must commit in phases to avoid holding one writer while another connection attempts to write the same file; history reconstruction documents this ordering explicitly (`src/spendguard/store/configuration/ledger_connection.py:642`, `src/spendguard/store/configuration/ledger_connection.py:694`, `src/spendguard/analyze/learning/history.py:149`). These phases are not an atomic multi-module transaction. Daily/monthly caps remain **check-then-record**: concurrent processes can each pass before another records, allowing overshoot. High-volume realtime usage also incurs per-call ledger writes and shared SQLite writer contention; pooling reduces connection overhead but does not remove these limits (`src/spendguard/manage/admission/gate.py:612`, `src/spendguard/manage/admission/gate.py:787`, `src/spendguard/manage/admission/gate.py:1477`).” |
- **SAFE-003-KG-13** | `docs/ARCHITECTURE.md:189` | “PARTIAL — Shared generation/reasoning parameter authority, effort observations and confirmed error healing. Persisted facts can be applied before verification; family-pattern seeds are existing implementation, not measured proof.” |
- **SAFE-003-KG-14** | `docs/ARCHITECTURE.md:394` | “Semantic pricing-name mapping is a stub; semantic freeform insight validation and residual LLM retag execution remain absent. Soft-deadline cancellation/escalation helpers are not integrated into an active observer.” |

## Open Questions

## Traceability

Partial evidence: `tests/test_submit.py:29–46,63–70` covers estimates and rates; `tests/test_batch_estimate_basis.py:46–101` covers measured and cold bases; `tests/test_bulk_delegate_keyed_and_estimate.py:68–83,102–117` covers deduplication and unknown prices. `tests/test_reasoning_estimate_coldfloor.py:48–53` expects caller max_tokens to override the floor, in tension with INTENT.md:121–123. `tests/test_gate.py:49–51` allows explicit over-cap authorization; AS-002 deliberately excludes it.

## Other Context

### Located cross-check findings

- Decision: unknown pricing and budgetless job decisions missing; see Decision.
- FR-001: ordinary estimates, cap and rates lack examples; see AS-001/002.
- Reasoning and cardinality: missing cold, warm and dedup oracles; see FR-002 and AS-005–007.
- Old G33/G63/G105/G143/G357: stretched mappings; see scenario ownership and named entry points.
- KNOWN GAP: reservation, effort, preflight and overshoot limitations omitted; see cited rows.
- Traceability: partial tests, caller ceiling tension and cap override omitted; see Traceability.

### Fan queue ownership (Owner 2026-12-15 12:45, 13:02, 15:06)

A live fan renews its owned queue leases until its coordinator ends. On completion, timeout, or submission failure, it settles or releases every row it claimed; completed results retain the existing checkpoint and partial-results formats. Queue cleanup stays with the existing queue owner and does not perform ledger scans or WAL maintenance on the request path.


Realtime calls without provider usage and with unknown image dimensions record an unestimated marker and its reason, for streams and non-streams; they never price fallback tokens. Unruled images still pass normal realtime prechecks, including refuse-metered. Disabled gate streaming helpers bypass admission, as do non-stream calls. Owner 2026-12-15 12:45: retain past records; 13:02: ship working behaviour and simplify iteratively; 15:06: keep request-path work bounded.
