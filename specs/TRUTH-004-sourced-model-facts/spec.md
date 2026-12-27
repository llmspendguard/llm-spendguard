# TRUTH-004 — Sourced Model Facts

**Status: DRAFT**

## Intent

> *Model facts are one SOURCED record* (`model_catalog` SSOT — price · limits · capabilities from LiteLLM, a verifiable FACT never a guess); every derived copy (`prices.json`) is GENERATED, never hand-edited.

Source: INTENT.md:129–130.

## Decision

**Owner decision, 2026-12-11:** refuse a paid batch when a price is unknown; a single call may run but must be recorded as UNPRICED, never as $0; refresh prices and served-model availability across providers. Fix sync so it cannot destroy measured facts, then finish the update; show the owner an estimate before paid re-verification of stale curated prices. No supported source establishes the alleged specific deletion incident.


**Owner decision, 2026-12-11:** Retired IDs point to the logical current available model; a cheaper newer generation is preferred; new provider models are included in the catalogue SSOT.

**Owner decision, 2026-12-20:** Prefer the catalog successor when the target path serves it. Use a cached served substitute only when there is no servable successor and the target path serves the substitute. The substitution notice must name the model actually dispatched. Owner 2026-12-15 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.

**PROPOSED — orchestrator interpretation:** Apply the price rule across providers: target a newer generation of at least the same tier that is cheaper than the family’s newest model. Record identity where the same model remains served under another ID. Author a target price only when two sources agree; otherwise record it as unpriced.

## Functional Requirements

- **TRUTH-004-FR-01** Maintain one sourced model record and generate its derived pricing copies; preserve measured facts during refresh.
- **TRUTH-004-FR-02** Refuse an unpriced paid batch before submission; record an allowed unpriced single call as UNPRICED, never $0.
- **TRUTH-004-FR-03** Fix sync so it cannot destroy measured facts, then finish refreshing provider prices and served-model availability. A sync cannot remove a fact whose source is not the upstream being synced. Show the owner an estimate before paid re-verification of stale curated prices.

- **TRUTH-004-FR-04** Source current model price, token bounds and capabilities from verifiable LiteLLM facts; consult server `/v1/models` first and fail open to local sync if unavailable. Keep payload `as_of`, fetch and server-ingest clocks distinct; advance row `as_of` only on tracked payload change. Unknown capabilities remain unknown (INTENT.md § What it does).
- **TRUTH-004-FR-05** Expose the same global facts to human users at anonymous `/catalog` and to agent/code consumers. A generated pricing projection derives from the sourced record; the physical form of a generated copy is not specified (INTENT.md § What it does and § Load-bearing guarantees).
- **TRUTH-004-FR-06** Catalogued Anthropic and OpenAI text/chat models have sourced batch input and output rates below their standard rates, or a reviewed exemption with evidence. Reconciliation names missing prices as gaps and excludes those results from priced counts. Owner 2026-12-15 13:02: ship working behaviour and simplify iteratively; 15:06: complete code and tests within time bounds.
- **TRUTH-004-FR-07** Layer catalog records by field: an absent or null overlay fact cannot erase a known shipped fact. Preserve seed-owned successor and dispatch facts; retain sourced facts against unsourced or older sourced replacements. Sync omits unknown fields, and the read-only catalog audit names and counts overlay omissions and disagreements. Owner 2026-12-21 07:04 (fix the gate eval defects): kimi-k3's sourced context window was hidden by a null in the synced overlay, refusing it as a judge.
- **TRUTH-004-FR-08** Recover omitted optional rates at read time from compatible, sourced cards of the same model, retaining each rate's provenance. Require an explicit rate or `not-offered` declaration when authoring changed base rates that omit a class known in the edited layer. Preserve inheritance from lower catalog layers and audit missing classes in the runtime catalog.

## Acceptance Scenarios

All scenarios are **UNPROVEN** and use independently specified fixture facts.

- **TRUTH-004-AS-01**
  - Requirement: FR-002
  - Given: model M has no sourced price
  - When: submit one paid batch
  - Then: expected refusal before dispatch, with zero submissions.
  - Oracle: expected refusal before dispatch, with zero submissions.
  - Entry point: Paid batch submission
  - Proving test: none yet
- **TRUTH-004-AS-02**
  - Requirement: FR-002
  - Given: M has no price and an explicit `GATE_ALLOW=1` override
  - When: execute one successful call
  - Then: expected one UNPRICED ledger record, not a zero-dollar priced charge. Permission does not require execution without that setup.
  - Oracle: expected one UNPRICED ledger record, not a zero-dollar priced charge. Permission does not require execution without that setup.
  - Entry point: Single-call gate
  - Proving test: none yet
- **TRUTH-004-AS-03**
  - Requirement: FR-003
  - Given: M has measured embedding limit 64 and price 1.
  - When: Apply independently supplied refresh facts changing price to 2 and availability from served to unserved.
  - Then: Price is 2, availability is unserved and measured limit remains 64.
  - Oracle: Price is 2, availability is unserved and measured limit remains 64.
  - Entry point: `sync_capabilities` refresh
  - Proving test: none yet
  - Core gate: yes
  - Reason: Refresh must preserve measured facts for the sourced record to remain truthful.
- **TRUTH-004-AS-10**
  - Requirement: FR-003
  - Given: A fact is sourced from another upstream.
  - When: Sync an upstream whose payload omits it; show the owner an estimate before paid re-verification of stale curated prices.
  - Then: The fact remains.
  - Oracle: The fact remains.
  - Entry point: Sync
  - Proving test: none yet
- **TRUTH-004-AS-04**
  - Requirement: FR-001, FR-005
  - Given: sourced M price 2, limit 64 and vision unknown with source LiteLLM
  - When: query catalog and generated price projection
  - Then: expected price 2 from both, limit 64, vision unknown and source provenance LiteLLM. No manual edit is needed.
  - Oracle: expected price 2 from both, limit 64, vision unknown and source provenance LiteLLM. No manual edit is needed.
  - Entry point: Catalog and generated price projection
  - Proving test: none yet
  - Core gate: yes
  - Reason: The sourced facts and generated pricing projection must agree.
- **TRUTH-004-AS-05**
  - Requirement: FR-004
  - Given: server fact price 2 and local fact price 1, server reachable
  - When: Run the scenario through its specified entry point.
  - Then: expected client price 2.
  - Oracle: expected client price 2.
  - Entry point: Client catalog sync
  - Proving test: none yet
- **TRUTH-004-AS-09**
  - Requirement: FR-004
  - Given: the server is unreachable and local sync fixture price is 3
  - When: Run the scenario through its specified entry point.
  - Then: expected client price 3 and a visible server-unavailable status.
  - Oracle: expected client price 3 and a visible server-unavailable status.
  - Entry point: Client catalog sync
  - Proving test: none yet
- **TRUTH-004-AS-06**
  - Requirement: FR-004
  - Given: payload as-of day 1, fetch day 2 and ingest day 3 with unchanged payload
  - When: refresh on day 4
  - Then: expected payload as-of day 1, fetch day 4, ingest day 3.
  - Oracle: expected payload as-of day 1, fetch day 4, ingest day 3.
  - Entry point: Refresh
  - Proving test: none yet
- **TRUTH-004-AS-08**
  - Requirement: FR-004
  - Given: payload price 1 with as-of day 1, independently supplied changed price 2 fetched on day 4
  - When: Run the scenario through its specified entry point.
  - Then: expected price 2 and payload as-of day 4.
  - Oracle: expected price 2 and payload as-of day 4.
  - Entry point: Refresh
  - Proving test: none yet
- **TRUTH-004-AS-07**
  - Requirement: FR-005
  - Given: Public catalog fact M has price 2 and limit 64.
  - When: Make an unauthenticated human request and agent/code read.
  - Then: Each returns the same facts without login.
  - Oracle: Each returns the same facts without login.
  - Entry point: `/catalog`
  - Proving test: none yet
- **TRUTH-004-AS-11**
  - Requirement: Owner decision, 2026-12-11; SAFE-004
  - Given: M supports medium but not high and the confirmed translation maps requested high to medium
  - When: submit with high
  - Then: expected execution at medium, warning, row `requested=high`, `effective=medium`, and estimate based on medium.
  - Oracle: expected execution at medium, warning, row `requested=high`, `effective=medium`, and estimate based on medium.
  - Entry point: Submit call
  - Proving test: none yet
- **TRUTH-004-AS-12**
  - Requirement: Gate requirement
  - Given: an optional paid refresh running where enforcement is required but not installed
  - When: start refresh
  - Then: expected refusal before any paid call.
  - Oracle: expected refusal before any paid call.
  - Entry point: Optional paid refresh
  - Proving test: none yet
## Known Gaps

- **TRUTH-004-KG-01** docs/ARCHITECTURE.md:187 `pricing` — PARTIAL — Layered curated/user/synced pricing, provenance, normalization, token/unit/batch cost, catalog/live/learned ceilings and freshness checks. Unknown cost produces zero plus explicit unpriced tracking. Automatic semantic catalog mapping is a STUB returning None.
- **TRUTH-004-KG-02** docs/ARCHITECTURE.md:189 `models` — PARTIAL — Shared generation/reasoning parameter authority, effort observations and confirmed error healing. Persisted facts can be applied before verification; family-pattern seeds are existing implementation, not measured proof.
- **TRUTH-004-KG-03** docs/ARCHITECTURE.md:193 `refresh` — PARTIAL — Optional paid web-assisted pricing lookup and explicit write mode; rejects truncated lookup replies. Direct SDK use relies on the installed gate rather than a local explicit require.
- **TRUTH-004-KG-04** `docs/ARCHITECTURE.md:143` — “PARTIAL — SDK interception for OpenAI/Anthropic realtime, Responses, embeddings, batches and streaming, plus budgets, explicit refusals, external-cost gate and accepted-batch booking. Incidental errors can fail open. `require()` proves at least one patch when SDKs are present, not every surface; no installed SDK passes vacuously. Unknown prices are loudly recorded as unpriced zero, not invented. Abandoned streams and fine-tuning training cost are not fully captured.” — TRUTH-004-AS-02/005/007; unpriced handling and external catalog verification — UNPROVEN
- **TRUTH-004-KG-05** `docs/ARCHITECTURE.md:251` — “PARTIAL — Estimate-first probes, cached health/auth/model shifts, remediation and alerts. Some failures become down-state observations; remediation consumes shortened errors.” — TRUTH-004-AS-02/005/007; unpriced handling and external catalog verification — UNPROVEN
- **TRUTH-004-KG-06** `docs/ARCHITECTURE.md:332` — “The **documented external catalog flow** is publication of this repository's `model_catalog.json` → server ingestion into a global curated catalog → anonymous `/api/public/catalog` and `/catalog`, plus authenticated `/v1/models?curated=1` overlays. Source-owned `as_of` dates are distinct from ingestion timestamps ([DATA_PLANE.md](DATA_PLANE.md), `docs/DATA_PLANE.md:149`). The client pull persists overlays above the shipped floor, preserves row dates and leaves existing data intact when unavailable (`src/spendguard/egress/saas.py:177`, `src/spendguard/store/reference_data/model_catalog.py:180`). The server/publication legs are contract documentation, not locally verified server capabilities.” — TRUTH-004-AS-02/005/007; unpriced handling and external catalog verification — UNPROVEN
- **TRUTH-004-KG-07** `docs/ARCHITECTURE.md:342` — “PARTIAL — Aggregate client linking, owned scopes, privacy, catalog/calibration/insight/work/status sync, taxonomy, commands and advisory/enforced policy retrieval. Server implementation is outside this tree. GPU sync precedes trust alarm; alarm blocks later ledger upload but unknown/error can continue. Unresolved org ownership uploads nothing.” — TRUTH-004-AS-02/005/007; unpriced handling and external catalog verification — UNPROVEN

## Open Questions

None recorded.

## Traceability

Capability, implementation, and end-to-end proving-test links: **NONE established**. The architecture citations describe current implementation, not proof of these scenarios.

Partial evidence only, not execution or end-to-end proof: `tests/test_catalog_gateway_integrity.py:426` and :461; `tests/test_catalog_layer_authoring_integrity.py:39`; `tests/test_sync_capabilities.py:26`, :62 and :104; `tests/test_catalog_overlay_sync.py:29`; `tests/test_embed_batch_ceiling.py:66`. `tests/test_model_catalog_ssot.py:48` expects a runtime projection without an on-disk generated artifact. `tests/test_gate_unpriced_hardfail.py:30` refuses an unpriced call without override; :51 allows the override with warning.

## Other Context

None.
