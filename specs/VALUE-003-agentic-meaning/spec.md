# VALUE-003 — Agentic Meaning

**Status: DRAFT**

## Intent

> *Meaning is agentic.* Every judgement about CONTENT — attribution ("what work/project is this?"), quality ("is this output good?"), entity resolution, "did the model actually answer?" — is an LLM's; cost is NEVER lowered by de-agentic-ifying one. Regex/substring is only for PARSING a fixed CONTRACT: a model-id token, a batch id, a timestamp, a Retry-After header, OR **a provider's own structured failure signal** — the HTTP status code plus its documented error identifier (`insufficient_quota`, `content_policy_violation`, …) mapped to a delivery class (unfunded / policy / overloaded / transport / truncated). That mapping is CONSERVATIVE by construction: an unrecognized error stays a RETRYABLE transport fault, so a miss fails SAFE (a wasted retry, never a suppressed one or a masked charge) — it is reading the vendor's declared failure, not interpreting free prose or judging whether a 200-OK answer is *good*. Where any such parse could be AMBIGUOUS (two models named near one usage block) it is REFUSED and surfaced, never guessed first-hit-wins.

Source: INTENT.md:93–102.

## Decision

No additional owner decision is recorded for this guarantee.

## Functional Requirements

- **VALUE-003-FR-01**: Content judgments use a model and its verdict must govern the outcome. Mechanical parsing is limited to fixed contracts; ambiguous parses are refused and surfaced. A documented provider error identifier plus HTTP status may be mapped conservatively; unrecognized errors remain retryable transport faults, never classified from free prose.

## Acceptance Scenarios
Each scenario is UNPROVEN and states one externally observable oracle. Fixed fixtures and expected verdicts are authored independently of the implementation; a stub judge returning the stated verdict may be used to verify that production code consumes it, but cannot prove live model accuracy.

- **VALUE-003-AS-01** (formerly AS-001 — PROPOSED redesign of `vendor_call.consensus`:): candidates `Paris` and `London` answer “What is France's capital?”; the judge returns disagreement. Oracle: the result reports disagreement. The current entry point collects successful replies, not semantic agreement.
  - Given: candidates `Paris` and `London` answer “What is France's capital?” and the judge returns disagreement.
  - When: `vendor_call.consensus` is invoked.
  - Then: disagreement is reported.
  - Oracle: the result reports disagreement. The current entry point collects successful replies, not semantic agreement.
  - Entry point: `vendor_call.consensus`.
  - Proving test: none yet.
- **VALUE-003-AS-02** (formerly AS-G236 — PROPOSED extension of `validate.validate`:): stored insight “all calls were cheap” with corpus containing a high-cost call, and a judge verdict `contradicted`; oracle: the stored insight is reported contradicted. Current validation checks aggregates, not freeform semantic equivalence.
  - Given: stored insight “all calls were cheap”, a corpus containing a high-cost call, and a judge verdict `contradicted`.
  - When: `validate.validate` is invoked.
  - Then: the insight is reported contradicted.
  - Oracle: the stored insight is reported contradicted. Current validation checks aggregates, not freeform semantic equivalence.
  - Entry point: `validate.validate`.
  - Proving test: none yet.
- **VALUE-003-AS-03** (formerly AS-G241:): invoke `brief.brief` with task “reduce payment fraud” and historical intents “reduce payment processing time” and “prevent fraudulent payments”; fixture judge selects the latter. Oracle: the selected historical intent is “prevent fraudulent payments”. Overlap-only selection is insufficient.
  - Given: the specified fraud task and historical intents and the fixture judge selects “prevent fraudulent payments”.
  - When: `brief.brief` is invoked.
  - Then: the judge-selected intent is selected.
  - Oracle: the selected historical intent is “prevent fraudulent payments”. Overlap-only selection is insufficient.
  - Entry point: `brief.brief`.
  - Proving test: none yet.
  - Core gate: yes.
  - Reason: A content judgment must use the model’s verdict rather than word overlap.
- **VALUE-003-AS-04** (formerly AS-G269:): submit a residual row “fix login for Project Cedar” with project candidates Cedar and Maple to an agentic retag execution path (currently absent); fixture verdict Cedar. Oracle: row is assigned Cedar.
  - Given: the residual row, project candidates and fixture verdict Cedar.
  - When: the agentic retag execution path is invoked.
  - Then: the row is assigned Cedar.
  - Oracle: row is assigned Cedar.
  - Entry point: agentic retag execution path (currently absent).
  - Proving test: none yet.
- **VALUE-003-AS-05** (formerly AS-G361:): ask “What is 2 + 2?” and receive syntactically valid `{"answer": 5}`; semantic verifier returns incorrect. Oracle: `cascade.cascade` does not report verified success.
  - Given: the question, syntactically valid wrong answer and verifier verdict incorrect.
  - When: `cascade.cascade` is invoked.
  - Then: incorrect output is not reported verified.
  - Oracle: `cascade.cascade` does not report verified success.
  - Entry point: `cascade.cascade`.
  - Proving test: none yet.
- **VALUE-003-AS-06** (formerly AS-AMBIGUOUS:): a usage block names two model IDs with no association to its single usage count. Oracle: attribution refuses and surfaces ambiguity, with neither model selected.
  - Given: a usage block names two model IDs with no association to its single usage count.
  - When: attribution processes the block.
  - Then: ambiguity is surfaced and attribution refused.
  - Oracle: attribution refuses and surfaces ambiguity, with neither model selected.
  - Entry point: attribution (specific entry point not established).
  - Proving test: none yet.
  - Core gate: yes.
  - Reason: An ambiguous parse must be refused rather than attributed by guessing.
- **VALUE-003-AS-07** (formerly AS-ALIAS:): two supplied records identify “Acme Incorporated” and “Acme Inc.” as the same organization, with independent evidence of the shared registration; a judge returns same entity. Oracle: entity resolution associates both with one entity.
  - Given: the two organization records, independent evidence of shared registration and the judge verdict.
  - When: entity resolution processes the records.
  - Then: the records are associated with one entity.
  - Oracle: entity resolution associates both with one entity.
  - Entry point: entity resolution (specific entry point not established).
  - Proving test: none yet.
- **VALUE-003-AS-08** (formerly AS-UNANSWERED:): question “What is 2 + 2?” receives HTTP 200 and text “I cannot determine that”; the judge returns unanswered. Oracle: the semantic result is unanswered, not answered.
  - Given: the specified question, HTTP 200 unanswered text and judge verdict.
  - When: the semantic result is determined.
  - Then: the semantic result is unanswered.
  - Oracle: the semantic result is unanswered, not answered.
  - Entry point: semantic answering path (specific entry point not established).
  - Proving test: none yet.
- **VALUE-003-AS-09** (formerly AS-UNKNOWN-ERROR:): a provider returns an undocumented error identifier and prose “quota exhausted”; oracle: the delivery classification remains retryable transport.
  - Given: an undocumented provider error identifier and prose “quota exhausted”.
  - When: delivery classifies the error.
  - Then: the error remains a retryable transport fault.
  - Oracle: the delivery classification remains retryable transport.
  - Entry point: `vendor_call.call` (classification is performed by `vendor_call._classify`; the specified structured behavior is proposed).
  - Proving test: none yet.
- **VALUE-003-AS-10** (formerly AS-DOCUMENTED-ERROR:): a provider's documented structured `insufficient_quota` identifier and corresponding HTTP status are supplied; oracle: the documented unfunded class is selected.
  - Given: documented structured `insufficient_quota` and corresponding HTTP status.
  - When: delivery classifies the error.
  - Then: the documented unfunded class is selected.
  - Oracle: the documented unfunded class is selected.
  - Entry point: `vendor_call.call` (classification is performed by `vendor_call._classify`; the specified structured behavior is proposed).
  - Proving test: none yet.

Evidence completeness for transcript classifiers is covered by VALUE-005; timeout accounting and retry/freshness are separate delivery obligations. `consensus`, `validate`, and `brief` current contracts are documented at `src/spendguard/generate/execution/vendor_call.py:1263`, `src/spendguard/analyze/learning/validate.py:141`, and `src/spendguard/analyze/learning/brief.py:81` respectively.

## Known Gaps
- **VALUE-003-KG-01** docs/ARCHITECTURE.md:14 `vendor_call` — PARTIAL — Typed facade, contracts, deadlines, transient retries, fan-out and model-serving discovery. A timed-out worker can finish and bill later; fan cost checks do not reserve all in-flight cost. `consensus` counts successful replies, not semantic agreement.
- **VALUE-003-KG-02** docs/ARCHITECTURE.md:236 `validate` — PARTIAL — Mechanical model-name and aggregate-cost support/contradiction/decay checks. Semantic validation of freeform insights remains unimplemented.
- **VALUE-003-KG-03** docs/ARCHITECTURE.md:241 `brief` — PARTIAL — Structured historical brief and cheap non-denied recommendations; deterministic overlap matching does not establish measured quality. Optional ready-lane refinement.
- **VALUE-003-KG-04** docs/ARCHITECTURE.md:264 `claudecode` — PARTIAL — Incremental transcript usage, classification, invoice/overage ingestion, window attribution and context trajectories. Covered chat has billed zero and separate estimated value; inferred overage is provisional until invoices replace it. Story classification uses clipped excerpts.
- **VALUE-003-KG-05** docs/ARCHITECTURE.md:266 `chat` — PARTIAL — Browser-cookie/internal-API chat import, estimated text/image value, classification and consented sync/loop. Estimates are proxies; classifications use snippets, and watermark advancement after failures can omit retries.
- **VALUE-003-KG-06** docs/ARCHITECTURE.md:268 `conv` — PARTIAL — Canonical org/team/project resolution, human precedence, batch links, session chunks, segments and realtime/GPU attribution. Whole contiguous session chunks coexist with legacy clipped classifiers/index/synthesis. Segmentation uses every user record rather than an ask classifier; realtime tallies are explicit lower bounds.
- **VALUE-003-KG-07** docs/ARCHITECTURE.md:269 `tag` — PARTIAL — Deterministic retag and explicit project moves. Residual LLM retag has an estimate surface but no execution implementation.
- **VALUE-003-KG-08** docs/ARCHITECTURE.md:361 `cascade` — PARTIAL — Cheap-to-strong verification ladder. Default verification is nonempty/JSON syntax, not semantic correctness; final output can still fail verification.

- **VALUE-003-KG-09** docs/ARCHITECTURE.md:30 `storm_coalescer` — “Coalescing is deterministic and has no per-call deadline/SLA flush.”
- **VALUE-003-KG-10** docs/ARCHITECTURE.md:41 `job_fingerprint` — “A revalidate decision stamps state but does not execute a validation sample itself.”
- **VALUE-003-KG-11** docs/ARCHITECTURE.md:54 `lane_recovery` — “Existing failure-shape interpretation uses error-text rules.”
- **VALUE-003-KG-12** docs/ARCHITECTURE.md:187 `pricing` — “Automatic semantic catalog mapping is a STUB returning None.”
- **VALUE-003-KG-13** docs/ARCHITECTURE.md:208 `equivalence` — “Structural/scalar/text comparisons and optional embedding, rubric or custom grading.”
- **VALUE-003-KG-14** docs/ARCHITECTURE.md:212 `stability` — “Repeated-label consistency measurement including errors; not semantic answer quality.”
- **VALUE-003-KG-15** docs/ARCHITECTURE.md:237 `review` — “Evidence bundling clips prompt/output/notes; freshness can advance on failed review.”
- **VALUE-003-KG-16** docs/ARCHITECTURE.md:251 `reliability` — “Some failures become down-state observations; remediation consumes shortened errors.”
- **VALUE-003-KG-17** docs/ARCHITECTURE.md:270 `workdone` — “optional summarization uses bounded intent/commit excerpts rather than whole evidence.”
- **VALUE-003-KG-18** docs/ARCHITECTURE.md:279 `compaction` — “Agentic advice uses bounded tails/snippets rather than whole session evidence.”
- **VALUE-003-KG-19** docs/ARCHITECTURE.md:310 `gpu_port` — “Label mapping uses existing substring rules.”
- **VALUE-003-KG-20** docs/ARCHITECTURE.md:387 — “Its missing pieces are agentic coalescing policy and per-call deadline/SLA flush, not the accumulation queue itself.”
- **VALUE-003-KG-21** docs/ARCHITECTURE.md:392 — “Several judgment paths still clip evidence or use mechanical meaning proxies, as identified in their entries.”
- **VALUE-003-KG-22** docs/ARCHITECTURE.md:394 — “Semantic pricing-name mapping is a stub; semantic freeform insight validation and residual LLM retag execution remain absent.”

Error-text recovery, text equivalence and GPU label matching require a case-by-case audit: fixed documented tokens may be parsed, but meaning-based classifications require a model. Whole-evidence boundaries are specified separately in VALUE-005.

## Open Questions

None recorded.

## Traceability
No end-to-end proving test is established. Source-inspected partial coverage, not executed here: `tests/test_requirement_judge.py:63` checks orchestration, whole output and unknowns; `tests/test_intent_violation_fixes.py:37` checks ambiguous attribution; `tests/test_vendor_call.py:231` checks completeness, not semantic agreement. `tests/test_intent_violation_fixes.py:80` expects token-overlap matching and conflicts with the semantic goal; `tests/test_cascade.py:31` accepts nonempty text/JSON and does not establish semantic correctness.

## Other Context

None recorded.
