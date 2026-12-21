# SAFE-001: Zero-only protection

## Intent

> “A $0-only call never pays to RETRY an unsuitable task.” (`INTENT.md:115`)
>
> “a lane miss on an unsuitable task — empty / off-shape / oversized / a transient quota it resets from — stays a $0 miss row, never a surprise metered charge.” (`INTENT.md:115-117`)

The infrastructure-down exception in `INTENT.md:117-120` needs the correction below.

**Status:** DRAFT. **Domain:** SAFE. **Scope:** `no_metered_fallback` / `--refuse-billed` lane misses.

## Decision

**Owner decision, 2026-12-11:** An infrastructure-down lane may fail over, but its metered leg must be capped and never open-ended. This supersedes the 2026-12-10 no-bill instruction for infrastructure-down only; unsuitable-task misses still never bill. Another $0 lane is tried first (`INTENT.md:117-119`).

**Owner decision, 2026-12-11:** Use the existing per-intent and total daily metered caps, bound the number of metered attempts, refuse loudly with an instruction to configure a cap if none is configured, treat a zero cap as never bill, and record each metered failover in its own ledger row marked as failover with its triggering lane failure.

## Functional Requirements

- **SAFE-001-FR-protected-pin** (owner 2026-12-20; 2026-12-15 12:45, 13:02 and 15:06): A caller-pinned subscription call targeting a lane protected by `advisor.shed_lanes` is refused before lane work. The refusal names the lane and the protection setting; the post-call leak tripwire remains a separate check.
- **SAFE-001-FR-17**: A retired or unavailable model must resolve to a servable successor under the same admission and budget controls, with the requested model, actual model, reason, decision basis and per-Mtok price delta returned and recorded. The regression guard exercises `gpt-5-nano` to `gpt-6-luna` on both metered OpenAI rejection and the Codex lane, including the ledger notice (owner 2026-12-20; 2026-12-15 13:02 ship working behaviour, simplify iteratively).
  The successor's own price must pass the caller's cap and budget; a refusal remains visible. Bandit delegation uses the same guarded adapter contract. Metered-only routing may recover an unavailable model, while an explicit model pin or measurement forbids substitution. Batch collection preserves structured provider errors, including errors in a provider error file, for the same successor decision (owner 2026-12-15 13:02 and 15:06).
  Before asynchronous batch submission, resolve every unavailable row to its successor, estimate the resulting requests against the caller's cap, and include the substitution notice in the submission result and ledger booking. On a structured model-unavailable batch failure, durably mark the model unserved and return the successor notice with a complete resubmit payload for that row. Queue admission constraints are separate work (owner 2026-12-15 13:02 and 15:06; 2026-12-20 batch scope).
  If estimation of the resolved successor fails, refuse before submission and record the cause; substitution does not bypass fail-closed admission. Retain the upload booking identifier while recording substitution evidence (owner 2026-12-15 12:45 retain records; 13:02 ship working behaviour; 15:06 complete code and tests within time bounds).

- **SAFE-001-FR-01**: An unsuitable-task miss (empty, off-shape, oversized, or transient quota) produces a $0 miss row and no metered retry (`INTENT.md:115-117`).
- **SAFE-001-FR-02**: Infrastructure-down (expired auth, CLI crash or rejected model) tries another $0 lane first, then uses metered service only within the confirmed caps when eligible (Owner decision, 2026-12-11; `INTENT.md:117-120`).
- **SAFE-001-FR-03**: Enforce the existing per-intent and total daily metered caps at dispatch and bound metered attempts; zero means no bill and an absent cap refuses loudly with an instruction to set one.
- **SAFE-001-FR-04**: Each metered failover is a separate ledger row marked as failover and identifying the triggering lane failure.
- **SAFE-001-FR-05**: Each call and retry has its own forensic row, linked to its root (`INTENT.md:106-108`).
- **SAFE-001-FR-06**: A spend refusal is non-ok, non-retryable, recorded, and its `.text` raises (`INTENT.md:133-135`).

- **SAFE-001-FR-09**: A size refusal records the measured prompt in characters and estimated tokens, the catalog model window or an explicit unknown naming the model, and recommends a sufficiently large `advisor.lane_models` model or splitting the item. Never prescribe login for a size refusal (Owner 2026-12-15 13:02: ship working behaviour, simplify iteratively; 15:06: complete code and tests within time bounds).

- **SAFE-001-FR-10**: A lane refusal identifies its structured cause and appropriate remedy; only an auth refusal suggests login. Preserve the complete lane error on the decision row, including the complete text of an exception raised by the lane, for both refusal and metered fallback. Spill oversized evidence rather than silently cutting it; display may use a preview. Strict-schema routing, lane errors, cooling or quota, unsupported providers, disabled executors, and image requests each name their own remedy (Owner 2026-12-15 12:45: records kept compactly; 13:02: ship working behaviour; 15:06: code and tests within time bounds). `tests/test_lane_refusal_error_retention.py` exercises a raised exception with a distinctive tail.

  If an existing compressed evidence segment is corrupt or cannot be verified, retain the complete lane error inline and report the storage failure; do not replace the refusal with a decompression exception (Owner 2026-12-15 12:45: records kept; 13:02: ship working behaviour; 15:06: complete code and tests within time bounds).

  Refusal-to-remedy inventory:

  | Cause | Remedy |
  | --- | --- |
  | `too-big` | Select a lane model with a sufficient window or split the item. |
  | Model marked unserved, with or without a substitute | Reprobe lane servability. |
  | `miss:auth` | Authenticate the lane. |
  | Strict schema | Allow metered dispatch or validate locally. |
  | Unsupported generation knobs | Allow metered dispatch or remove the knobs. |
  | Lane admission shed | Retry later or allow metered dispatch. |
  | Image input | Allow metered service or remove the image. |
  | Provider without a subscription lane | Choose a supported provider or allow metered service. |
  | Executor does not enable the lane | Enable the lane in the executor or allow metered service. |
  | `miss:empty` | Retry the lane or allow metered service. |
  | `miss:shape_miss` | Adjust the output shape or allow metered service. |
  | `miss`, `not-eligible` | Choose an eligible lane or allow metered service. |
  | Cooling, `miss:quota`, `miss:rate_limit` | Retry after the cooldown or quota window clears. |
  | `miss:lane_error` or an otherwise unrecognized cause | Run the reliability remediation. |

- **SAFE-001-FR-11**: Reliability sweeps enumerate registered lanes even when ordinary dispatch is disabled. A sweep that measures no lanes or whose probes all exceed the overall deadline is UNREVIEWED with exit 1; a completed sweep with any failed resource exits 2 in both text and JSON modes. An aborted probe is recorded separately and does not replace the last real measurement or its timestamp. Status reports deadline-aborted probes as not measured with age and marks rows older than the configured health age stale. A valid Claude result is interpreted according to its structured response, including zero-token stop-sequence results (Owner 2026-12-15 13:02: ship working behaviour; 15:06: code and tests within time bounds).

- **SAFE-001-FR-12**: A missing probe target cannot erase a prior provider measurement when a receipt reads health. An early timeout remains a measured failure even when its timeout was clipped to the overall budget; only actual deadline exhaustion aborts measurement. A lane probe with empty output and no structured proof of a valid stop is not live. Executor evidence reaches the decision intact, including initial and final queue diagnostics; invalid UTF-8 is represented reversibly, and a failed oversized-evidence write or verification is reported without preventing refusal or authorized fallback (Owner 2026-12-15 12:45: retain records; 13:02: ship working behaviour; 15:06: complete code and tests within time bounds).

- **SAFE-001-FR-13**: Health measurements and unmeasured attempts are distinct for each resource kind and name: a lane result must not replace or clear its same-named metered provider's evidence. Legacy measurements and attempts belong to their recorded kind. A legacy reason has no kind and was written alongside a same-name attempt; associate it only with that recorded attempt, never an unrelated kind, and ignore an orphan reason. Historical overwrites mean its original provenance cannot always be established. Keep legacy records without request-path migration (Owner 2026-12-15 12:45: retain records; 13:02: ship working behaviour; 15:06: complete code and tests within time bounds).

- **SAFE-001-FR-14**: Preserve the conservative no-target state until a real measurement, independently of the latest unmeasured attempt's reason and timestamp. A later deadline must appear as the latest attempt in the receipt without replacing the prior measurement or its timestamp (Owner 2026-12-15 12:45: retain records; 13:02: ship working behaviour; 15:06: complete code and tests within time bounds).

- **SAFE-001-FR-15**: Balance extraction may use a subscription lane with local validation of its requested schema. An invalid response or an unknown available balance carries a named reason (Owner 2026-12-15 13:02: ship working behaviour; 15:06: complete code and tests within time bounds).

- **SAFE-001-FR-16**: Persist the whole error for every failed lane attempt and expose it through ledger reads. Classify structured rate limits, deadline exhaustion, confirmed authentication failures, unserved models, oversized payloads, transient errors and unknown errors, with class-specific remedies. Retry rate limits and transient failures within the caller's deadline. Readiness uses a rolling window of persisted failures and a successful serve refreshes lane health. The receipt identifies its 24-hour refusal window and groups failures by class, separate from routing decisions. Catalog reconciliation marks models unserved when a successful lane listing excludes them (Owner 2026-12-15 12:45: keep past records; 13:02: ship working behaviour; 15:06: complete code and tests within time bounds).
- **SAFE-001-FR-18**: Extract structured provider status and error codes from a JSON-encoded pool error message as well as ordinary nested envelopes, so a model-not-found rejection creates the durable lane-unserved mark and the lane-drop preflight excludes it. Substitute selection for a lane considers only its declared or measured served IDs minus rejected IDs; revalidate cached choices against that target and record the reason for replacing an unserved choice. Prefer a catalog successor when the target serves it; otherwise preserve the agentic decision over the eligible candidates and reject an invalid answer. Owner 2026-12-15 12:45: retain records; 13:02: ship working behaviour; 15:06: complete code and tests within time bounds. Proofs: `tests/test_lane_structured_model_rejection.py` and `tests/test_lane_target_substitute.py`.

- **SAFE-001-FR-07**: Determine the split from the structured miss reason, never error prose (`INTENT.md:119–120`).
- **SAFE-001-FR-08**: When a caller has requested never to be billed, refuse an image request that cannot use a subscription lane before any provider send, without a bill. The refusal explains why and tells the caller to allow billed service to proceed. This is the unsuitable-task rule, not infrastructure-down capped failover (Owner decision, 2026-12-11).

## Acceptance Scenarios

All scenarios are **UNPROVEN** at the public boundary. Costs below are synthetic test prices, not product prices. A reservation holds projected exposure at admission; incurred cost is recorded on completion and replaces its reservation. Unknown exposure is not available room.

- **SAFE-001-AS-07** (FR-02–05; `adapters.call`): Initial free lane fails with structured `auth`; no other free lane is ready. Per-intent and daily caps are $1 each, prior incurred spend $0.20, one metered attempt is allowed and its fixture exposure and completed charge are $0.30. Expect exactly one metered send and two attempt rows: a $0 root auth failure and a $0.30 failover retry linked to that root and identifying its auth failure.
  - Given: Initial free lane fails with structured `auth`; no other free lane is ready. Per-intent and daily caps are $1 each, prior incurred spend $0.20, one metered attempt is allowed and its fixture exposure and completed charge are $0.30.
  - When: Exercise `adapters.call`.
  - Then: The observed result matches the oracle.
  - Oracle: exactly one metered send and two attempt rows: a $0 root auth failure and a $0.30 failover retry linked to that root and identifying its auth failure.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **SAFE-001-AS-08** (FR-03; `adapters.call`): With each cap $1, prior incurred spend $0.40 and one concurrent $0.35 reservation, a proposed $0.30 retry is refused before dispatch: zero new metered sends. Release or replace reservations only after terminal accounting; a completed $0.35 charge is recorded as incurred, not added twice.
  - Given: With each cap $1, prior incurred spend $0.40 and one concurrent $0.35 reservation, a proposed $0.30 retry is refused before dispatch: zero new metered sends. Release or replace reservations only after terminal accounting; a completed $0.35 charge is recorded as incurred, not added twice.
  - When: Exercise `adapters.call`.
  - Then: The observed result matches the oracle.
  - Oracle: With each cap $1, prior incurred spend $0.40 and one concurrent $0.35 reservation, a proposed $0.30 retry is refused before dispatch: zero new metered sends. Release or replace reservations only after terminal accounting; a completed $0.35 charge is recorded as incurred, not added twice.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **SAFE-001-AS-09** (FR-03; `adapters.call`): With both caps absent and no free alternative, expect zero metered sends and a refusal naming the need to configure caps. A disabled cap is absent, not unlimited room.
  - Given: With both caps absent and no free alternative.
  - When: Exercise `adapters.call`.
  - Then: The observed result matches the oracle.
  - Oracle: zero metered sends and a refusal naming the need to configure caps. A disabled cap is absent, not unlimited room.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **SAFE-001-AS-10** (FR-03; `adapters.call`): With either applicable cap zero and no free alternative, expect zero metered sends and a recorded refusal.
  - Given: With either applicable cap zero and no free alternative.
  - When: Exercise `adapters.call`.
  - Then: The observed result matches the oracle.
  - Oracle: zero metered sends and a recorded refusal.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
  - Core gate: yes
  - Reason: A zero cap must prevent billed dispatch.
- **SAFE-001-AS-11** (FR-01, FR-07; `adapters.call`): For each structured empty, off-shape, oversized or resettable-quota miss, expect one $0 miss row and zero metered sends.
  - Given: For each structured empty, off-shape, oversized or resettable-quota miss.
  - When: Exercise `adapters.call`.
  - Then: The observed result matches the oracle.
  - Oracle: one $0 miss row and zero metered sends.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
  - Core gate: yes
  - Reason: An unsuitable miss must never trigger billed retry.
- **SAFE-001-AS-12** (FR-02; `adapters.call`): With an auth failure followed by one successful alternative free lane, expect exactly two free attempts and zero metered sends.
  - Given: With an auth failure followed by one successful alternative free lane.
  - When: Exercise `adapters.call`.
  - Then: The observed result matches the oracle.
  - Oracle: exactly two free attempts and zero metered sends.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **SAFE-001-AS-13** (FR-07; `adapters.call`): With identical error prose and structured reasons `auth` and `empty`, expect infrastructure recovery for the former and zero metered sends for the latter; with different prose but the same `empty` reason, both remain zero-only.
  - Given: With identical error prose and structured reasons `auth` and `empty`.
  - When: Exercise `adapters.call`.
  - Then: The observed result matches the oracle.
  - Oracle: infrastructure recovery for the former and zero metered sends for the latter; with different prose but the same `empty` reason, both remain zero-only.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **SAFE-001-AS-14** (FR-04–05; `adapters.call`): With root auth failure, failed free retry, then a failed metered retry, expect exactly three attempt rows: both retries point to the root; the metered row identifies the original auth failure as its trigger and preserves its own failure identity.
  - Given: With root auth failure, failed free retry, then a failed metered retry.
  - When: Exercise `adapters.call`.
  - Then: The observed result matches the oracle.
  - Oracle: exactly three attempt rows: both retries point to the root; the metered row identifies the original auth failure as its trigger and preserves its own failure identity.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **SAFE-001-AS-15** — PROPOSED (FR-03; `adapters.call`): With an unknown metered price, unknown quota, or unknown auth for a purported alternative, do not infer cap room or readiness; surface the unknown and make zero metered sends until admission is demonstrably safe.
  - Given: With an unknown metered price, unknown quota, or unknown auth for a purported alternative, do not infer cap room or readiness; surface the unknown and make zero metered sends until admission is demonstrably safe.
  - When: Exercise `adapters.call`.
  - Then: The observed result matches the oracle.
  - Oracle: With an unknown metered price, unknown quota, or unknown auth for a purported alternative, do not infer cap room or readiness; surface the unknown and make zero metered sends until admission is demonstrably safe.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **SAFE-001-AS-06** (FR-06; `vendor_call.call`): On a deliberate gate refusal before dispatch, expect one recorded `GATE_REFUSED`, `ok=false`, `.text` raises, one attempt, and zero provider sends.
  - Given: On a deliberate gate refusal before dispatch.
  - When: Exercise `vendor_call.call`.
  - Then: The observed result matches the oracle.
  - Oracle: one recorded `GATE_REFUSED`, `ok=false`, `.text` raises, one attempt, and zero provider sends.
  - Entry point: `vendor_call.call`.
  - Proving test: none yet.
- **SAFE-001-AS-16** (FR-01; CLI `--refuse-billed`): With two bulk items, first completed and second unsuitable, expect one saved result, one $0 failure, zero metered sends and non-success status; resume sends only the unfinished item and preserves the first result.
  - Given: With two bulk items, first completed and second unsuitable.
  - When: Exercise `CLI --refuse-billed`.
  - Then: The observed result matches the oracle.
  - Oracle: one saved result, one $0 failure, zero metered sends and non-success status; resume sends only the unfinished item and preserves the first result.
  - Entry point: `CLI --refuse-billed`.
  - Proving test: none yet.
- **SAFE-001-AS-17** (FR-01; `adapters.call`): For a strict-schema unsuitable lane miss and an explicit model/vendor pin, expect no metered retry and no substitution that violates the pin.
  - Given: For a strict-schema unsuitable lane miss and an explicit model/vendor pin.
  - When: Exercise `adapters.call`.
  - Then: The observed result matches the oracle.
  - Oracle: no metered retry and no substitution that violates the pin.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **SAFE-001-AS-18** (FR-08; `adapters.call`): Refuse a zero-only image request before provider dispatch.
  - Given: A caller requests never to be billed and submits an image request that cannot use a subscription lane.
  - When: The caller invokes `adapters.call` with the image request.
  - Then: The request is refused.
  - Oracle: No provider send occurs and no bill is incurred; the refusal explains that the image cannot use a subscription lane and says to allow billed service to proceed.
  - Entry point: `adapters.call`.
  - Proving test: none yet.

## Known Gaps

Table columns: | Architecture evidence | Expected scenario |


- **SAFE-001-KG-01** | `docs/ARCHITECTURE.md:63`, lane_balance **PARTIAL**: “Caps are checked between chunks; in-flight chunks can overshoot.” | SAFE-001-AS-08 — UNPROVEN; concurrent in-flight spending can breach a cap. |
- **SAFE-001-KG-02** | `docs/ARCHITECTURE.md:14`, vendor_call **PARTIAL**: “fan cost checks do not reserve all in-flight cost.” | SAFE-001-AS-08 — UNPROVEN for fan-out. |
- **SAFE-001-KG-03** | `docs/ARCHITECTURE.md:158`: “Daily/monthly caps remain **check-then-record**: concurrent processes can each pass before another records, allowing overshoot.” | SAFE-001-AS-08 — UNPROVEN across processes. |

- **SAFE-001-KG-04** | `docs/ARCHITECTURE.md:51` | “PARTIAL — Measured per-call quota cost, overage avoidance and plan-fraction preflight. Unknown quota can skip checks, so this is not universal fail-closed quota enforcement.” |
- **SAFE-001-KG-05** | `docs/ARCHITECTURE.md:54` | “BUILT — Typed recovery proof, bounded free retry and authorization before paid fallback. Existing failure-shape interpretation uses error-text rules.” |
- **SAFE-001-KG-06** | `docs/ARCHITECTURE.md:55` | “PARTIAL — Cached quota/overage risk, health/auth/cooldown-aware alternatives and confirmed substitutes. Actual cap refusal does not invent an alternate; unknown auth is not always rejected, and an auth-over-quota setting is unused.” |
- **SAFE-001-KG-07** | `docs/ARCHITECTURE.md:121` | “Off unless configured; `llm`, `compute`, `total`” |
- **SAFE-001-KG-08** | `docs/ARCHITECTURE.md:143` | “PARTIAL — SDK interception for OpenAI/Anthropic realtime, Responses, embeddings, batches and streaming, plus budgets, explicit refusals, external-cost gate and accepted-batch booking. Incidental errors can fail open. `require()` proves at least one patch when SDKs are present, not every surface; no installed SDK passes vacuously. Unknown prices are loudly recorded as unpriced zero, not invented. Abandoned streams and fine-tuning training cost are not fully captured.” |
- **SAFE-001-KG-09** | `docs/ARCHITECTURE.md:187` | “PARTIAL — Layered curated/user/synced pricing, provenance, normalization, token/unit/batch cost, catalog/live/learned ceilings and freshness checks. Unknown cost produces zero plus explicit unpriced tracking. Automatic semantic catalog mapping is a STUB returning None.” |
- **SAFE-001-KG-10** | `docs/ARCHITECTURE.md:393` | “Bulk/checkpoint budgeting and schema/image/reasoning identity have the limitations listed above; timeout does not imply cancellation or zero bill.” |

## Open Questions

- **SAFE-001-OQ-01 — Owner decision, 2026-12-11:** Refuse a zero-only image request without dispatch or billing; see FR-08 and AS-18.

## Traceability

The guarded lane-miss refusal carries the requested model into its decision record and remedy, including model-specific cooldowns. `tests/test_metered_transition_sites.py` covers this path. Owner 2026-12-15 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.

Related registry records include C009 ledger read and C031 ask; a registry declaration is not proof. `tests/test_lane_down_overrides_refuse_billed.py:32` exercises a private path and patched lane, not the public provider and ledger boundary. `tests/test_lane_metered_refusal_contract.py:33` patches routing/provider calls, not the complete CLI flow. Neither proves the new capped failover scenarios. An offline recorded provider boundary is a proposed way to prove sends without paid calls.

Partial evidence: `tests/test_comprehend_p0_constraints.py:64–85`, `tests/test_strict_schema_honors_no_metered_fallback.py:85–94`, and `tests/test_lane_cli_refusal_estimate_regression.py:33–118` cover free-first, schema refusal and CLI resume respectively, not the complete contracts. `tests/test_lane_down_overrides_refuse_billed.py:49–66` and `tests/test_refuse_billed.py:75–86` assert infrastructure refusal with no configured cap; this is not conclusive against capped recovery. Shared reservation semantics are in SAFE-004.

## Other Context

### Located cross-check findings

- FR-01/02: structural classification omitted; see FR-07 and AS-13.
- AS-07/08/12: recovery, cap and successful-free-lane oracles incomplete; see revised scenarios.
- FR-05 and AS-06: lineage and callable unspecified; see AS-14 and AS-06.
- KNOWN GAP: quota, auth, price and disabled caps omitted; see added cited rows and AS-15.
- Scope: CLI, resume, schema and pins omitted; see AS-16/17.
- Traceability: free-first, schema and CLI tests and no-cap contrary tests omitted; see Traceability.
- FR-03/04 status: later owner confirmation settles cap and row mechanics; see Decision.


### Documents to correct

`docs/VISION.md:7` says “A vision call MUST ride the metered API.” `docs/VISION.md:14-16` says “image-bearing work is capability-routed to a served metered vision model and estimate/cap checked before dispatch”. `docs/VISION.md:100` says “A vision call bills the metered API (`executor="api"`, `cost > 0`) — it is never `$0`-lane-served.” Qualify these statements to include refusal of zero-only image requests before dispatch.

Replace this exact passage in `INTENT.md:117-120`:

> The ONE deliberate exception: a lane that is infrastructure-DOWN (auth expired / CLI crash / rejected model) still fails over (another $0 lane first, then metered) — losing work to a dead lane is the silent-empty this program exists to kill. Which case it is a STRUCTURAL split on the miss reason (`lane_error`/`auth` vs an unsuitable-task reason), never a parse of the error prose (that is the agentic remediation's job).

With:

> The ONE deliberate exception: a lane that is infrastructure-DOWN (auth expired / CLI crash / rejected model) fails over to another $0 lane first, then uses metered service only within the confirmed caps when eligible; it must never be open-ended. Which case it is remains a STRUCTURAL split on the miss reason (`lane_error`/`auth` vs an unsuitable-task reason), never a parse of the error prose (that is the agentic remediation's job).

Lane probe result integrity (Owner 2026-12-15 13:02 and 15:06): An overall-deadline-aborted lane probe is unmeasured and leaves prior cached probe evidence unchanged. `lanes --probe` exits 0 for healthy measurements, 1 when none are measured or a deadline leaves the probe incomplete, and 2 for measured failures; the help states these outcomes.

Lane status and refusal evidence (Owner 2026-12-15 13:02 and 15:06): A status view without a probe exits successfully without a probe health verdict. When free-lane retries fail, the refusal preserves each distinct attempt error in observation order. The health outcome guard rejects independently computed probe exits, including boolean exits.

Gemini lane spelling (Owner 2026-12-15 13:02 and 15:06): A successful nonempty CLI model listing is retained separately from observed model successes with its own freshness timestamp. A fresh listing that omits the effort-composed model ID refuses dispatch and names a known successor for explicit selection; unserved IDs are excluded from judge candidates. When the listing is missing or stale, dispatch the composed ID as `listing_unverified` and request a refresh by the existing background owner. A reactive model-not-found result remains the evidence for marking an ID unserved.

The background owner's successful fresh listing reconciles durable marks through the audited single-writer store: listed IDs clear their marks with the listing as the recorded basis, and previously known IDs absent from the listing are marked unserved. A missing or stale listing never clears a mark (Owner 2026-12-15 12:45, 13:02 and 15:06).
