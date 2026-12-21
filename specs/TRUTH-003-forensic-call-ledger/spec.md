# TRUTH-003 — Forensic Call Ledger

**Status: DRAFT**

## Intent

> *Every call is on the queryable ledger whatever its fate* — metered success, $0 lane, or failure — with its full forensic outcome (kind · http_status · provider_error · attempts · disposition); a retry is its OWN row linked to the root (`retry_of`). A failure is never dropped.

Source: INTENT.md:106–108.

Writer lease diagnostics are removed before releasing the exclusive lease, so
ordinary release does not leave a former holder in the diagnostic sidecar.
The descriptor-pressure test scales its persistence and wait budgets with the
runner's measured scale, consistent with the owner's 2026-12-15 13:02 direction
to ship working behavior and 15:06 direction to keep tests within time bounds.

## Decision

Owner decision, 2026-12-10, as narrowed by the 2026-12-11 capped-failover decision: an unsuitable-task lane miss is an error row and never bills; infrastructure-down failover may bill only within caps. The earlier owner statement calls for SQLite SSOT and one core behind API, MCP and CLI. The gate-internal-error rule in AS-G143 is **PROPOSED**, delegated by the owner; it is not an owner decision.

## Functional Requirements

- **TRUTH-003-FR-01** Record every physical call and retry as a separate durable queryable forensic row, including metered successes, free-lane calls and failures. Preserve actual `kind`, `http_status`, `provider_error`, `attempts`, `disposition`, metered/free status and `retry_of` root linkage; unknown usage or price must remain explicitly unknown/unpriced, never falsely zero.
- **TRUTH-003-FR-02** Record the reasoning effort sent separately from the effort applied. When none was sent, use only a sourced model-default fact, recording its basis; otherwise leave the applied effort unknown with reason `model_default_unknown`. Preserve a sent Anthropic thinking budget as such.
- **TRUTH-003-FR-03** Preserve provider-reported reasoning token counts on the call and its spend event, including Anthropic counts when reported. Missing usage remains unknown rather than being inferred.
- **TRUTH-003-FR-04** Reasoning-token backfill must default to an estimate and report matched and unmatched counts; update only records joined by an exact existing call identity. Never infer identity from model, timestamp or call class.
- **TRUTH-003-FR-05** The bounded call reader and by-id event lookup expose `disposition_reason`, `provider_error`, `retry_after`, `http_status` and `attempts` consistently through the API, CLI and MCP. The lookup selects the requested calls or spend-events table and does not scan the ledger.

These requirements follow the owner-approved accounting fix of 2026-12-20 and the owner's 2026-12-15 12:45, 13:02 and 15:06 directions on durable records, working behaviour and bounded resource use. Any live migration belongs to an existing background owner and proceeds in bounded, resumable batches.

## Acceptance Scenarios

The following gap-oriented contracts are **PROPOSED** where broader than FR-001 and are **UNPROVEN**. Each specifies one fixture and one expected outcome; adjacent delivery and admission behavior does not prove ledger cardinality by itself.

- **TRUTH-003-AS-01**
  - Given: abandoned stream `s` has no final usage or billing evidence
  - When: query the ledger
  - Then: exactly one row for `s` records abandonment and UNKNOWN cost.
  - Oracle: exactly one row for `s` records abandonment and UNKNOWN cost.
  - Entry point: Not established by this scenario.
  - Proving test: none yet
  - Core gate: yes
  - Reason: An abandoned stream is a call whose fate must be recorded.
- **TRUTH-003-AS-13**
  - Given: queue result payload `R` exceeds the configured storage limit and is valid JSON
  - When: settle and retrieve it
  - Then: retrieved payload equals the whole `R` and parses successfully.
  - Oracle: retrieved payload equals the whole `R` and parses successfully.
  - Entry point: `src/spendguard/manage/token_operations/lane_queue.py`: `settle` and queue retrieval.
  - Proving test: none yet
- **TRUTH-003-AS-14**
  - Given: Anthropic batch `b` has provider state `ended`, `callio.batch_status(b)` returns `ended`.
  - When: Perform the action described in the fixture.
  - Then: Given Anthropic batch `b` has provider state `ended`, `callio.batch_status(b)` returns `ended`.
  - Oracle: Given Anthropic batch `b` has provider state `ended`, `callio.batch_status(b)` returns `ended`.
  - Entry point: `callio.batch_status(b)`
  - Proving test: none yet
- **TRUTH-003-AS-15**
  - Given: accepted Anthropic batch `b` contains terminal items `x` and `y`
  - When: poll its persisted manifest
  - Then: exactly `x` and `y` are recorded once, with zero resubmissions. The pre-persistence crash is covered separately by AS-010.
  - Oracle: exactly `x` and `y` are recorded once, with zero resubmissions. The pre-persistence crash is covered separately by AS-010.
  - Entry point: Not established by this scenario.
  - Proving test: none yet
- **TRUTH-003-AS-16**
  - Given: `require()` enforcement is active and the gate itself raises before dispatch
  - When: Exercise the action described below.
  - Then: attempt one call; provider dispatch count is zero and the error is surfaced.
  - Oracle: attempt one call; provider dispatch count is zero and the error is surfaced.
  - Entry point: Not established by this scenario.
  - Proving test: none yet
- **TRUTH-003-AS-17**
  - Given: provider B fails after A succeeds and B has an existing correction of 7
  - When: sync
  - Then: B remains partial and its correction remains 7.
  - Oracle: B remains partial and its correction remains 7.
  - Entry point: `src/spendguard/analyze/reconciliation/ledger_sync.py`: `sync`.
  - Proving test: none yet
- **TRUTH-003-AS-18**
  - Given: one streamed raw HTTP call under required enforcement and no supported pre-spend admission
  - When: attempt the call
  - Then: it is refused before dispatch and exactly one refusal outcome is queryable. Oversized and unknown-length coverage is AS-011.
  - Oracle: it is refused before dispatch and exactly one refusal outcome is queryable. Oversized and unknown-length coverage is AS-011.
  - Entry point: Not established by this scenario.
  - Proving test: none yet
- **TRUTH-003-AS-19**
  - Given: an exported span with 100 input tokens of which 40 are cached and independent fixture prices of 2 per input and 1 per cached token
  - When: ingest once
  - Then: its single record retains cached count 40 and priced cost 160.
  - Oracle: its single record retains cached count 40 and priced cost 160.
  - Entry point: `src/spendguard/generate/spend_capture/otel_ingest.py`: `ingest`.
  - Proving test: none yet
- **TRUTH-003-AS-20**
  - Given: realtime experiment attempt `z` raises a fixture provider error
  - When: query after processing
  - Then: exactly one failure row for `z` contains that error.
  - Oracle: exactly one failure row for `z` contains that error.
  - Entry point: `src/spendguard/analyze/measurement/experiment.py`: `experiment`.
  - Proving test: none yet
- **TRUTH-003-AS-21**
  - Given: an Anthropic batch with groups A and B containing one distinct call each
  - When: backfill
  - Then: exactly two rows appear, one per call.
  - Oracle: exactly two rows appear, one per call.
  - Entry point: `src/spendguard/generate/spend_capture/backfill.py`: `backfill`.
  - Proving test: none yet
- **TRUTH-003-AS-22**
  - Given: two independently observed calls, model A at cost 2 and model B at cost 5
  - When: import their session
  - Then: the two rows retain A/2 and B/5 respectively.
  - Oracle: the two rows retain A/2 and B/5 respectively.
  - Entry point: `src/spendguard/generate/spend_capture/codex.py`: `update` and `sync`.
  - Proving test: none yet
- **TRUTH-003-AS-23**
  - Given: a transcript whose decisive project evidence occurs only in the tail and an independently supplied correct project A
  - When: classify the whole transcript
  - Then: the recorded project is A. Retry after import failure is a separate contract.
  - Oracle: the recorded project is A. Retry after import failure is a separate contract.
  - Entry point: `src/spendguard/generate/spend_capture/chat.py`: `classify_chat_allocations`.
  - Proving test: none yet
- **TRUTH-003-AS-24**
  - Given: one LiteLLM call under required enforcement without an admission path
  - When: attempt dispatch
  - Then: zero provider dispatches and one queryable refusal.
  - Oracle: zero provider dispatches and one queryable refusal.
  - Entry point: Not established by this scenario.
  - Proving test: none yet
- **TRUTH-003-AS-25**
  - Given: one streamed Bedrock call under required enforcement without an admission path
  - When: attempt dispatch
  - Then: zero provider dispatches and one queryable refusal.
  - Oracle: zero provider dispatches and one queryable refusal.
  - Entry point: Not established by this scenario.
  - Proving test: none yet
- **TRUTH-003-AS-26**
  - Given: one streamed Vertex call under required enforcement without an admission path
  - When: attempt dispatch
  - Then: zero provider dispatches and one queryable refusal.
  - Oracle: zero provider dispatches and one queryable refusal.
  - Entry point: Not established by this scenario.
  - Proving test: none yet
- **TRUTH-003-AS-27**
  - Given: two successful calls to distinct models A and B of one vendor returning `a` and `b`
  - When: query results
  - Then: both A/`a` and B/`b` are retained.
  - Oracle: both A/`a` and B/`b` are retained.
  - Entry point: `src/spendguard/interface/crossllm.py`: `ask`.
  - Proving test: none yet
### Independent ledger oracles

Each fixture below is queried through the public ledger read surface after a fresh process restart. Each tuple is `(id, retry_of, kind, http_status, provider_error, attempts, disposition, charge)`; `null` means no value, UNKNOWN is not zero. These fixture values specify the contract rather than current implementation. All are **UNPROVEN**.

- **TRUTH-003-AS-02**
  - Given: Metered success
  - When: Perform the action described in the fixture.
  - Then: fixture attempt `a`, HTTP 200, charge 5; expected exactly `(a, null, metered, 200, null, 1, success, 5)`.
  - Oracle: fixture attempt `a`, HTTP 200, charge 5; expected exactly `(a, null, metered, 200, null, 1, success, 5)`.
  - Entry point: Public ledger read surface after a fresh process restart.
  - Proving test: none yet
- **TRUTH-003-AS-03**
  - Given: Free-lane success
  - When: Perform the action described in the fixture.
  - Then: fixture attempt `b`, no HTTP transport, no provider error; expected exactly `(b, null, free, null, null, 1, success, 0)`.
  - Oracle: fixture attempt `b`, no HTTP transport, no provider error; expected exactly `(b, null, free, null, null, 1, success, 0)`.
  - Entry point: Public ledger read surface after a fresh process restart.
  - Proving test: none yet
- **TRUTH-003-AS-04**
  - Given: Root `c` receives HTTP 503 with error `overloaded`; physical retry `d` succeeds with HTTP 200 and charge 4. Expected exactly `(c, null, metered, 503, overloaded, 1, transient_failure, UNKNOWN)` and `(d, c, metered, 200, null, 2, success, 4)`.
  - When: Perform the action described in the fixture.
  - Then: Root `c` receives HTTP 503 with error `overloaded`; physical retry `d` succeeds with HTTP 200 and charge 4. Expected exactly `(c, null, metered, 503, overloaded, 1, transient_failure, UNKNOWN)` and `(d, c, metered, 200, null, 2, success, 4)`.
  - Oracle: Root `c` receives HTTP 503 with error `overloaded`; physical retry `d` succeeds with HTTP 200 and charge 4. Expected exactly `(c, null, metered, 503, overloaded, 1, transient_failure, UNKNOWN)` and `(d, c, metered, 200, null, 2, success, 4)`.
  - Entry point: Public ledger read surface after a fresh process restart.
  - Proving test: none yet
  - Core gate: yes
  - Reason: A failed call and its retry must remain separately queryable and linked.
- **TRUTH-003-AS-05**
  - Given: Gate refusal `e`, no dispatch
  - When: Perform the action described in the fixture.
  - Then: expected exactly `(e, null, metered, null, null, 1, GATE_REFUSED, 0)` and zero provider dispatches.
  - Oracle: expected exactly `(e, null, metered, null, null, 1, GATE_REFUSED, 0)` and zero provider dispatches.
  - Entry point: Public ledger read surface after a fresh process restart.
  - Proving test: none yet
- **TRUTH-003-AS-06**
  - Given: Unknown-provider preflight `f`, no dispatch
  - When: Perform the action described in the fixture.
  - Then: expected exactly `(f, null, metered, null, null, 1, PREFLIGHT_UNMET, 0)` and zero retries.
  - Oracle: expected exactly `(f, null, metered, null, null, 1, PREFLIGHT_UNMET, 0)` and zero retries.
  - Entry point: Public ledger read surface after a fresh process restart.
  - Proving test: none yet
- **TRUTH-003-AS-07**
  - Given: Deadline `g` expires after dispatch and provider billing is unavailable
  - When: Perform the action described in the fixture.
  - Then: expected exactly `(g, null, metered, null, null, 1, DEADLINE_EXCEEDED, UNKNOWN)`; a late billed completion must be reconciled without a second physical-call row.
  - Oracle: expected exactly `(g, null, metered, null, null, 1, DEADLINE_EXCEEDED, UNKNOWN)`; a late billed completion must be reconciled without a second physical-call row.
  - Entry point: Public ledger read surface after a fresh process restart.
  - Proving test: none yet
- **TRUTH-003-AS-08**
  - Given: One physical metered call `h` is observed by both SDK and HTTP capture, HTTP 200, cost 2
  - When: Perform the action described in the fixture.
  - Then: expected exactly `(h, null, metered, 200, null, 1, success, 2)`.
  - Oracle: expected exactly `(h, null, metered, 200, null, 1, success, 2)`.
  - Entry point: Public ledger read surface after a fresh process restart.
  - Proving test: none yet
- **TRUTH-003-AS-09**
  - Given: Force the durable recorder's write to fail for metered attempt `i` whose provider returned HTTP 200 at cost 3; the operation reports a recording failure. After recovery and restart the query yields exactly `(i, null, metered, 200, null, 1, success, 3)`. **PROPOSED:** durable recovery mechanism.
  - When: Perform the action described in the fixture.
  - Then: Force the durable recorder's write to fail for metered attempt `i` whose provider returned HTTP 200 at cost 3; the operation reports a recording failure. After recovery and restart the query yields exactly `(i, null, metered, 200, null, 1, success, 3)`. **PROPOSED:** durable recovery mechanism.
  - Oracle: Force the durable recorder's write to fail for metered attempt `i` whose provider returned HTTP 200 at cost 3; the operation reports a recording failure. After recovery and restart the query yields exactly `(i, null, metered, 200, null, 1, success, 3)`. **PROPOSED:** durable recovery mechanism.
  - Entry point: Public ledger read surface after a fresh process restart.
  - Proving test: none yet
- **TRUTH-003-AS-10**
  - Given: Provider accepts batch `j` with one item, then process crashes before local acceptance persistence; after restart and provider lookup, exactly one accepted batch and one terminal item row are visible, with zero resubmissions. **PROPOSED:** recovery contract.
  - When: Perform the action described in the fixture.
  - Then: Provider accepts batch `j` with one item, then process crashes before local acceptance persistence; after restart and provider lookup, exactly one accepted batch and one terminal item row are visible, with zero resubmissions. **PROPOSED:** recovery contract.
  - Oracle: Provider accepts batch `j` with one item, then process crashes before local acceptance persistence; after restart and provider lookup, exactly one accepted batch and one terminal item row are visible, with zero resubmissions. **PROPOSED:** recovery contract.
  - Entry point: Public ledger read surface after a fresh process restart.
  - Proving test: none yet
- **TRUTH-003-AS-11**
  - Given: Feed one oversized and one unknown-length HTTP body, containing distinct successful calls `u` and `v`, through a capture fixture that skips both; the coverage report names exactly `u` and `v` as uncaptured and does not claim completeness. **PROPOSED:** gap reporting for unsupported capture.
  - When: Perform the action described in the fixture.
  - Then: Feed one oversized and one unknown-length HTTP body, containing distinct successful calls `u` and `v`, through a capture fixture that skips both; the coverage report names exactly `u` and `v` as uncaptured and does not claim completeness. **PROPOSED:** gap reporting for unsupported capture.
  - Oracle: Feed one oversized and one unknown-length HTTP body, containing distinct successful calls `u` and `v`, through a capture fixture that skips both; the coverage report names exactly `u` and `v` as uncaptured and does not claim completeness. **PROPOSED:** gap reporting for unsupported capture.
  - Entry point: Public ledger read surface after a fresh process restart.
  - Proving test: none yet
- **TRUTH-003-AS-12**
  - Given: Two cached realtime records of 3 and 7 belong to independently established projects A and B; after sync the public query reports A=3 and B=7, not a representative allocation. **PROPOSED:** exact per-project recovery where evidence supports it.
  - When: Perform the action described in the fixture.
  - Then: Two cached realtime records of 3 and 7 belong to independently established projects A and B; after sync the public query reports A=3 and B=7, not a representative allocation. **PROPOSED:** exact per-project recovery where evidence supports it.
  - Oracle: Two cached realtime records of 3 and 7 belong to independently established projects A and B; after sync the public query reports A=3 and B=7, not a representative allocation. **PROPOSED:** exact per-project recovery where evidence supports it.
  - Entry point: Public ledger read surface after a fresh process restart.
  - Proving test: none yet
AS-013–019, AS-023 and AS-024–026 describe adjacent delivery, admission, attribution or financial contracts; they do not alone prove FR-001. Their broader policies require their own governing spec and are **PROPOSED** here where not otherwise sourced. TRUTH-004 governs unpriced values; TRUTH-005 governs unknown cost evidence.

## Known Gaps

- **TRUTH-003-KG-01** docs/ARCHITECTURE.md:38 `lane_queue` — PARTIAL — Separate SQLite durable lease queue: fingerprint deduplication, completed-result reuse, priority/deadline/retry/lease expiry, batch ownership and adoption, pause/recovery, archival purge and migration. Saturation parks without burning attempts. Predictive batch offload defaults off. Stored result JSON is capped at 4,000 bytes and can become unparsable, yielding an empty result.
- **TRUTH-003-KG-02** docs/ARCHITECTURE.md:102 `callio` — PARTIAL — Captured prompt/output samples, provider-history recovery, batch status and keyed OpenAI/Anthropic collection. Live oversized prompts are explicitly skipped; historical snippets may lack replayable system/schema evidence. `batch_status` is OpenAI-only.
- **TRUTH-003-KG-03** docs/ARCHITECTURE.md:103 `batch_tracker` — PARTIAL — Durable pre-submit manifests, lease IDs, orphan adoption and terminal completeness proofs, preventing accepted batch rebuy. Provider acceptance and local persistence are not atomic. Polling calls the OpenAI-only status helper even for Anthropic, leaving that path erroneous until expiry.
- **TRUTH-003-KG-04** docs/ARCHITECTURE.md:143 `gate` — PARTIAL — SDK interception for OpenAI/Anthropic realtime, Responses, embeddings, batches and streaming, plus budgets, explicit refusals, external-cost gate and accepted-batch booking. Incidental errors can fail open. `require()` proves at least one patch when SDKs are present, not every surface; no installed SDK passes vacuously. Unknown prices are loudly recorded as unpriced zero, not invented. Abandoned streams and fine-tuning training cost are not fully captured.
- **TRUTH-003-KG-05** docs/ARCHITECTURE.md:165 `ledger_sync` — PARTIAL — Capture completeness, batch true-down and realtime reconstruction/sync. Realtime evidence is cached/forensic with representative project attribution, not comprehensive provider billing truth. Some fetch failures lack full completeness flags; correction clearing can precede failed-provider skips.
- **TRUTH-003-KG-06** docs/ARCHITECTURE.md:166 `http_capture` — PARTIAL — Best-effort httpx/requests/urllib response capture with SDK duplicate suppression. **Capture only, no pre-spend enforcement**; streams and some oversized/unknown-length bodies are skipped.
- **TRUTH-003-KG-07** docs/ARCHITECTURE.md:170 `otel_ingest` — PARTIAL — Stable trace/span deduplicated exported-cost or priced-token ingestion. Cache token metadata affects price but is not fully forwarded; candidate counts can include deduplicated rows.
- **TRUTH-003-KG-08** docs/ARCHITECTURE.md:207 `experiment` — PARTIAL — Stored-I/O A/B pilot/equivalence experiments and guarded OpenAI/Anthropic batch promotion. Realtime exceptions can be silently skipped; effort variants are internal rather than a public axis.
- **TRUTH-003-KG-09** docs/ARCHITECTURE.md:239 `backfill` — PARTIAL — OpenAI completed/cancelled and Anthropic history backfill with intent linkage/dedup. Later model groups in a multi-model Anthropic batch can be skipped.
- **TRUTH-003-KG-10** docs/ARCHITECTURE.md:265 `codex` — PARTIAL — Codex usage import, project classification, daily value and sync; final session model can misprice mixed-model usage.
- **TRUTH-003-KG-11** docs/ARCHITECTURE.md:266 `chat` — PARTIAL — Browser-cookie/internal-API chat import, estimated text/image value, classification and consented sync/loop. Estimates are proxies; classifications use snippets, and watermark advancement after failures can omit retries.
- **TRUTH-003-KG-12** docs/ARCHITECTURE.md:318 `litellm_adapter` — PARTIAL — Success-callback accounting, skipping already-gated SDK paths; capture only, not pre-spend enforcement.
- **TRUTH-003-KG-13** docs/ARCHITECTURE.md:319 `bedrock_adapter` — PARTIAL — boto3 response capture; streams are not consumed and unknowns remain unpriced. No admission gate.
- **TRUTH-003-KG-14** docs/ARCHITECTURE.md:320 `vertex_adapter` — PARTIAL — Sync/async generation and embedding capture; no streaming capture or pre-spend enforcement, with best-effort failure handling.
- **TRUTH-003-KG-15** docs/ARCHITECTURE.md:358 `crossllm` — PARTIAL — Stable ask/vision facade, budgetless estimate, priced-model preflight, vendor fan/first execution and durable vision delegation. Multiple models from the same vendor can collide in vendor-keyed result maps.
- **TRUTH-003-KG-16** `docs/ARCHITECTURE.md:14` — “PARTIAL — Typed facade, contracts, deadlines, transient retries, fan-out and model-serving discovery. A timed-out worker can finish and bill later; fan cost checks do not reserve all in-flight cost. `consensus` counts successful replies, not semantic agreement.” — TRUTH-003-AS-07/009/011/012; unknown usage, durability and attribution — UNPROVEN
- **TRUTH-003-KG-17** `docs/ARCHITECTURE.md:30` — “PARTIAL — In-memory Future-based prospective queue. Cohorts flush at realtime budget, maximum wait, or idle gap; rolling reservations and pacing determine realtime versus Batch execution. Failed/missing keyed items alone retry; a batch submission failure is not bisected into repeated purchases. Bounded close warns about abandoned work. Coalescing is deterministic and has no per-call deadline/SLA flush.” — TRUTH-003-AS-07/009/011/012; unknown usage, durability and attribution — UNPROVEN
- **TRUTH-003-KG-18** `docs/ARCHITECTURE.md:84` — “PARTIAL — Default warm ACP execution with cold CLI handling for known pinned aliases. Reasoning/max-token arguments are ignored; usage can be estimated or unknown.” — TRUTH-003-AS-07/009/011/012; unknown usage, durability and attribution — UNPROVEN
- **TRUTH-003-KG-19** `docs/ARCHITECTURE.md:167` — “BUILT — Physical-call and retry-root metadata, actual executor/model/effort, contract feedback, quality measurements and routing summaries. Metadata can survive prompt logging being disabled; some recording errors are swallowed.” — TRUTH-003-AS-07/009/011/012; unknown usage, durability and attribution — UNPROVEN
- **TRUTH-003-KG-20** `docs/ARCHITECTURE.md:187` — “PARTIAL — Layered curated/user/synced pricing, provenance, normalization, token/unit/batch cost, catalog/live/learned ceilings and freshness checks. Unknown cost produces zero plus explicit unpriced tracking. Automatic semantic catalog mapping is a STUB returning None.” — TRUTH-003-AS-07/009/011/012; unknown usage, durability and attribution — UNPROVEN
- **TRUTH-003-KG-21** `docs/ARCHITECTURE.md:264` — “PARTIAL — Incremental transcript usage, classification, invoice/overage ingestion, window attribution and context trajectories. Covered chat has billed zero and separate estimated value; inferred overage is provisional until invoices replace it. Story classification uses clipped excerpts.” — TRUTH-003-AS-07/009/011/012; unknown usage, durability and attribution — UNPROVEN
- **TRUTH-003-KG-22** `docs/ARCHITECTURE.md:268` — “PARTIAL — Canonical org/team/project resolution, human precedence, batch links, session chunks, segments and realtime/GPU attribution. Whole contiguous session chunks coexist with legacy clipped classifiers/index/synthesis. Segmentation uses every user record rather than an ask classifier; realtime tallies are explicit lower bounds.” — TRUTH-003-AS-07/009/011/012; unknown usage, durability and attribution — UNPROVEN

## Open Questions

None recorded.

## Traceability

Capability, implementation, and end-to-end proving-test links: **NONE established**. The architecture citations describe current implementation, not proof of these scenarios.

Partial evidence only, not executed or end-to-end proof: `tests/test_fell_from_ledger.py:47`; `tests/test_subscription_exec.py:89` mocks recording; `tests/test_honestreview_error_capture.py:57` checks wire fields; `tests/test_a_vendor_that_could_not_answer.py:91` counts attempts but not rows; `tests/test_stream_capture.py:83` and `tests/test_stream_wrap_dispatch.py:37` cover stream paths. `tests/test_deadline_cancel_waste.py:103` expects zero cost and tokens despite uncertain billed usage, adverse to explicit UNKNOWN.

## Other Context

None.

### Governed-call retention under contention

Governed calls submit complete retained content to the existing ledger writer's
bounded queue without waiting for writer availability or completion while an
admission slot is held. The submitting caller serializes, hashes and compresses
the complete bodies and constructs references and statement parameters before
queue admission, so slow preparation cannot occupy the shared writer. The writer
performs the retention transaction on its owned connection. Queue admission and write failures must not fail the governed
call; each failure is reported as a named content-retention gap with the call
identifier and error type. The queued job uses its executing owner's connection,
without resolving the home again; a missing connection is a named gap before
any retention SQL runs. This follows owner 2026-12-15 12:45 on preserving
records compactly, 13:02 on shipping working behaviour and simplifying
iteratively, and 15:06 on bounded time and space. The existing writer owns this
work; no new daemon, request-path ledger scan, or request-path WAL maintenance
is introduced.

### Rollup audit writer admission

Owner decisions 2026-12-15 at 12:45, 13:02 and 15:06 retain past work and
require bounded time and space. The existing queue maintenance owner builds
reasoning-token identity counts in resumable rowid batches over append-only
gate telemetry. A backfill uses those counts only after the index has caught up
to its ledger snapshot; otherwise it reports that maintenance is incomplete.
Neither indexing nor a whole-ledger identity scan runs on the request path.

Writer connection startup and the separately submitted schema initialization each use
the configured ledger startup budget; other writes retain their own write budget.
Startup expiry is reported as `LedgerStartupDeadline`. A queued write can be cancelled
at its deadline and its callback will never run. Once its callback starts, the caller
waits for its true result for the configured in-flight outcome budget; if that budget
expires, `LedgerWriteOutcomeUnknown` reports that the write may have committed. This
follows Owner 2026-12-15 13:02 and 15:06 on working behaviour and bounded time.

The background daily-rollup audit submits its cursor initialization, progress,
and completion as bounded jobs to the ledger's single writer. Its day comparisons
remain on short snapshots outside writer admission. Schema setup and audit state
therefore cannot commit across one another's write transactions. This follows
the owner's 2026-12-15 13:02 direction to ship working behaviour and simplify
iteratively, and 15:06 requirement for bounded time and space. Schema writer
reservation waits for independent SQLite writers within the existing operation
deadline; expiration is reported as `LedgerQueryDeadline`.

### Compact retained call bodies

Owner 2026-12-15 12:45 requires compact, quickly readable records; the existing
30-day content retention period remains unchanged. Owner 13:02 directs working
behaviour and iterative simplification, and owner 15:06 requires bounded time
and space. Each complete prompt, system and response JSON body is stored once
by SHA-256 and zlib-compressed; retained rows reference those bodies. Reads
resolve both legacy inline and interned representations without changing the
content. A background owner migrates legacy rows in bounded, resumable
transactions, including rows written by older processes. Purging a row releases
its references and removes a body atomically when its final reference disappears.
The existing queue maintenance owner separately records and time-bounds the
resumable call I/O metadata backfill, reporting the rows moved alongside the
other ledger maintenance results and performing the WAL checkpoint in the
background. This implements the owner's 2026-12-15 12:45 retention and quick-read
requirements and 15:06 bounded time and space requirement.
Declared compressed ledger columns are read through their decoding accessors.
Tests enforce this at SQLite's runtime authorizer and execution boundaries, including
cached statements, dynamic SQL and reads through views; normal production
connections do not install the guard. Guarding and accessor reads preserve the
caller's transaction and savepoint ownership, including on cursor cleanup.
This preserves the owner's 12:45 quick-read requirement without imposing the
guard's per-read cost on production (15:06 bounded time and space).
