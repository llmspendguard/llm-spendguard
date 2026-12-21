# VALUE-005 — Whole Evidence

Owner 2026-12-15 13:02 and 15:06: ship working behavior within time bounds. Bulk gate judging partitions complete samples against the evaluation model's declared context window, aggregates the verdicts, and names any individual sample that cannot fit as a gap; it never cuts evidence.

**Status: DRAFT**

## Intent

> *Never truncate the evidence a judgement reads.* A reviewer / judge / classifier — and an embedding's input — is sent WHOLE (stream or chunk if large), never a silent head-slice.

Source: INTENT.md:124–125.

## Decision

No additional owner decision is recorded for this guarantee.

## Functional Requirements

- **VALUE-005-FR-01** VALUE-005-FR-01: Send all evidence needed by a judgment or embedding; stream or chunk it without dropping parts.
- **VALUE-005-FR-02** A judge's input bound comes from a sourced catalog context-window fact. When absent, the refusal names the model, missing fact, and catalog authoring or sync remedy (owner 2026-12-15 13:02 and 15:06).

## Acceptance Scenarios


All scenarios are UNPROVEN. The fixture strings below are complete input units; the oracle observes the production send boundary, reconstructing all chunks in order. A named gap replaces a result when a unit cannot be preserved; no head-only evidence is accepted.

- **VALUE-005-AS-01** (previous label: AS-001:) `bulkgate.eval_job` receives the sample item `BEGIN` + 12,100 `x` characters + `TAIL: reject`. Oracle: concatenated judge evidence contains that exact complete item in order.
  - Given: The sample item is `BEGIN` + 12,100 `x` characters + `TAIL: reject`.
  - When: Call bulkgate.eval_job with the sample.
  - Then: The judge receives the complete item in order.
  - Oracle: Concatenated judge evidence contains the exact complete item in order.
  - Entry point: `bulkgate.eval_job`.
  - Proving test: none yet.
  - Core gate: yes
  - Reason: A decisive tail must reach the judgment.
- **VALUE-005-AS-02** (previous label: AS-G237:) `review.review` receives prompt `p-start|p-tail`, output `o-start|o-tail`, notes `n-start|n-tail`. Oracle: the judge receives each of those three complete strings in order.
  - Given: Prompt is `p-start|p-tail`, output is `o-start|o-tail`, and notes are `n-start|n-tail`.
  - When: Call review.review.
  - Then: All three strings reach the judge in order.
  - Oracle: The judge receives each complete string in order.
  - Entry point: `review.review`.
  - Proving test: none yet.
- **VALUE-005-AS-03** (previous label: AS-G251:) `reliability.remediate` receives the complete error `connection failed|provider detail: expired credential`. Oracle: that entire error reaches the decision call.
  - Given: The complete error is `connection failed|provider detail: expired credential`.
  - When: Call reliability.remediate.
  - Then: The whole error reaches the decision call.
  - Oracle: The decision call receives the entire error.
  - Entry point: `reliability.remediate`.
  - Proving test: none yet.
- **VALUE-005-AS-04** (previous label: AS-G264:) `claudecode.sync` classifies a transcript with records `user: build Maple`, `assistant: done`, `user: correction, project is Cedar`. Oracle: the classifier receives those three records in order.
  - Given: The transcript contains `user: build Maple`, `assistant: done`, and `user: correction, project is Cedar`.
  - When: Call claudecode.sync.
  - Then: The classifier receives all records in order.
  - Oracle: The classifier receives the three complete records in order.
  - Entry point: `claudecode.sync`.
  - Proving test: none yet.
- **VALUE-005-AS-05** (previous label: AS-G266:) `chat.classify` receives the same three-record transcript. Oracle: the classifier receives all three records in order.
  - Given: The transcript contains `user: build Maple`, `assistant: done`, and `user: correction, project is Cedar`.
  - When: Call chat.classify.
  - Then: The classifier receives all records in order.
  - Oracle: The classifier receives the three complete records in order.
  - Entry point: `chat.classify`.
  - Proving test: none yet.
- **VALUE-005-AS-06** (previous label: AS-G268:) `conv.attribute_segments` receives that three-record conversation as one declared segment. Oracle: the classifier receives the complete segment in order.
  - Given: One declared segment contains `user: build Maple`, `assistant: done`, and `user: correction, project is Cedar`.
  - When: Call conv.attribute_segments.
  - Then: The classifier receives the whole segment in order.
  - Oracle: The classifier receives the complete segment in order.
  - Entry point: `conv.attribute_segments`.
  - Proving test: none yet.
- **VALUE-005-AS-07** (previous label: AS-G270:) `workdone.summarize` receives a declared commit evidence unit `commit: fix|diff: first line|diff: final security fix`. Oracle: its model receives that entire unit.
  - Given: The declared commit evidence unit is `commit: fix|diff: first line|diff: final security fix`.
  - When: Call workdone.summarize.
  - Then: The model receives the whole unit.
  - Oracle: The model receives the entire declared unit.
  - Entry point: `workdone.summarize`.
  - Proving test: none yet.
- **VALUE-005-AS-08** (previous label: AS-G279:) `compaction.agentic_advise` receives session `user: preserve Cedar|assistant: acknowledged|user: continue`. Oracle: its model receives the entire session in order.
  - Given: The session is `user: preserve Cedar|assistant: acknowledged|user: continue`.
  - When: Call compaction.agentic_advise.
  - Then: The model receives the whole session in order.
  - Oracle: The model receives the entire ordered session.
  - Entry point: `compaction.agentic_advise`.
  - Proving test: none yet.
- **VALUE-005-AS-09** (previous label: AS-FILES:) `adapters.call(files=...)` receives a UTF-8 file containing `first\nlast\n`. Oracle: attachment text at the model boundary is exactly `first\nlast\n`.
  - Given: A UTF-8 attachment contains `first\nlast\n`.
  - When: Call adapters.call(files=...).
  - Then: The model boundary receives the full attachment text.
  - Oracle: Attachment text at the model boundary exactly equals `first\nlast\n`.
  - Entry point: `adapters.call(files=...)`.
  - Proving test: none yet.
- **VALUE-005-AS-10** (previous label: AS-AUDIT:) `audit.deep` receives one readable file `first\nlast\n`. Oracle: its ordered model chunks reconstruct exactly `first\nlast\n`.
  - Given: One readable file contains `first\nlast\n`.
  - When: Call audit.deep.
  - Then: The model chunks preserve the file in order.
  - Oracle: Ordered model chunks reconstruct exactly `first\nlast\n`.
  - Entry point: `audit.deep`.
  - Proving test: none yet.
- **VALUE-005-AS-11** (previous label: AS-EMBED:) `adapters.embed` receives ordered inputs `["abcdef", "gh"]` with a fixture provider ceiling of three characters; transport rejects the oversized attempt and accepts chunks. Oracle: the accepted input units are exactly `[(0, "abc"), (0, "def"), (1, "gh")]` in that order: three chunks reconstructing two inputs. Vector aggregation semantics remain to be specified; chunk vectors are not assumed equivalent to a whole-input vector.
  - Given: Inputs are `["abcdef", "gh"]`; the fixture provider ceiling is three characters, rejecting the oversized attempt and accepting chunks.
  - When: Call adapters.embed.
  - Then: The two inputs are reconstructed from three ordered accepted chunks.
  - Oracle: Accepted units are exactly `[(0, "abc"), (0, "def"), (1, "gh")]` in order.
  - Entry point: `adapters.embed`.
  - Proving test: none yet.
  - Core gate: yes
  - Reason: Each embedding input must reach the provider whole or in complete chunks.
- **VALUE-005-AS-12** (previous label: AS-EMBED-GAP:) with the same inputs, provider recovery cannot accept even one chunk of the first item. Oracle: the result names the first item as an irrecoverable gap rather than returning a complete-looking embedding for it.
  - Given: Inputs are `["abcdef", "gh"]` and provider recovery cannot accept even one chunk of the first item.
  - When: Call adapters.embed.
  - Then: The result names the irrecoverable first input as a gap.
  - Oracle: The first item is reported as an irrecoverable gap rather than a complete-looking embedding.
  - Entry point: `adapters.embed`.
  - Proving test: none yet.

Delivery blocking, review freshness, and import retry are separate obligations; see DELIVERY-001. Complete structured replies are governed by DELIVERY-007-output-budget, independently of the evidence oracle.

## Known Gaps

Table columns: | Architecture | Quoted status and gap |


- **VALUE-005-KG-01** | docs/ARCHITECTURE.md:105 `bulkgate` | PARTIAL — Fresh estimate/test/eval evidence tied to contract and data signatures, realtime checks, latency/output learning and runaway checks. Default mode warns rather than blocks. Evaluation clips evidence to its first 12,000 characters with notice, so is not whole-evidence judging. |
- **VALUE-005-KG-02** | docs/ARCHITECTURE.md:237 `review` | PARTIAL — High-cost insight review/freshness. Evidence bundling clips prompt/output/notes; freshness can advance on failed review. |
- **VALUE-005-KG-03** | docs/ARCHITECTURE.md:251 `reliability` | PARTIAL — Estimate-first probes, cached health/auth/model shifts, remediation and alerts. Some failures become down-state observations; remediation consumes shortened errors. |
- **VALUE-005-KG-04** | docs/ARCHITECTURE.md:264 `claudecode` | PARTIAL — Incremental transcript usage, classification, invoice/overage ingestion, window attribution and context trajectories. Covered chat has billed zero and separate estimated value; inferred overage is provisional until invoices replace it. Story classification uses clipped excerpts. |
- **VALUE-005-KG-05** | docs/ARCHITECTURE.md:266 `chat` | PARTIAL — Browser-cookie/internal-API chat import, estimated text/image value, classification and consented sync/loop. Estimates are proxies; classifications use snippets, and watermark advancement after failures can omit retries. |
- **VALUE-005-KG-06** | docs/ARCHITECTURE.md:268 `conv` | PARTIAL — Canonical org/team/project resolution, human precedence, batch links, session chunks, segments and realtime/GPU attribution. Whole contiguous session chunks coexist with legacy clipped classifiers/index/synthesis. Segmentation uses every user record rather than an ask classifier; realtime tallies are explicit lower bounds. |
- **VALUE-005-KG-07** | docs/ARCHITECTURE.md:270 `workdone` | PARTIAL — Git/intent work summaries and rollups; optional summarization uses bounded intent/commit excerpts rather than whole evidence. |
- **VALUE-005-KG-08** | docs/ARCHITECTURE.md:279 `compaction` | PARTIAL — Preservation guidance, precompact/session-start records, digest and measured compaction ratios. Agentic advice uses bounded tails/snippets rather than whole session evidence. |

- **VALUE-005-KG-09** | docs/ARCHITECTURE.md:33 `whole_job` | “Per-intent grouping takes the first nonempty system/schema rather than partitioning heterogeneous contracts.” |
- **VALUE-005-KG-10** | docs/ARCHITECTURE.md:38 `lane_queue` | “Stored result JSON is capped at 4,000 bytes and can become unparsable, yielding an empty result.” |
- **VALUE-005-KG-11** | docs/ARCHITECTURE.md:63 `lane_balance` | “Checkpoint keys omit schema/reasoning/images.” |
- **VALUE-005-KG-12** | docs/ARCHITECTURE.md:102 `callio` | “Live oversized prompts are explicitly skipped; historical snippets may lack replayable system/schema evidence.” |
- **VALUE-005-KG-13** | docs/ARCHITECTURE.md:235 `advisor` | “Mining selects bounded aggregate insights.” |
- **VALUE-005-KG-14** | docs/ARCHITECTURE.md:256 `audit` | “Unread files can yield no findings, so absence alone is not complete coverage proof.” |
- **VALUE-005-KG-15** | docs/ARCHITECTURE.md:311 `resources` | “Forensic remote reconstruction is bounded/heuristic, not complete truth; account top-ups proxy consumed compute and residuals remain unattributed.” |

For mining and reconstruction, selecting an explicitly declared input unit is distinct from silently cutting a selected unit; whether bounded selection is adequate depends on the declared decision scope. The architecture's queue and bulkgate claims may be stale: `tests/test_lane_queue_result_durability.py:35` specifies durable complete results and explicit gaps, and `tests/test_eval_whole_sample_chunking.py:136` inspects whole-sample prompts and refusal; neither was run here. `src/spendguard/manage/admission/bulkgate.py:90` declares whole-sample judging. Reconcile the map against current behavior before treating either quotation as verified.

## Open Questions

## Traceability

No end-to-end proving test is established. Source-inspected partial coverage, not executed here: `tests/test_eval_whole_sample_chunking.py:136`, `tests/test_embed_batch_ceiling.py:81`, `tests/test_llm_files.py:65`, `tests/test_audit_deep_evidence_whole.py:25`, `tests/test_lane_remediation.py:37`, `tests/test_chat_whole_evidence.py:19`, `tests/test_attribution.py:43`, and `tests/test_compaction_agentic_advise.py:27`. The latter covers short sessions; no inspected test establishes G237 or G270 end to end. Coverage of a boundary does not prove live semantic accuracy.

## Other Context
