# VALUE-008: Exact request reuse

**Status: DRAFT.** INTENT.md:137-141 names caching as a cost-control rail.

## Intent

## Decision

**Owner decision, 2026-12-11:** Identical input to the same provider and model returns the known result within a TTL: default 24 hours, declared per intent; a week is acceptable for a pinned dated model id. The entry also expires when the model's catalogue record changes. Identity is the whole request by exact hash (provider, model, effective effort, system and user content, output contract, generation parameters, attachment hashes), never similarity. Only successful, contract-valid results are reused; measurement and sampling calls bypass it. A reuse is its own $0 ledger row linked to the original and counted on the savings axis. Duplicates inside one bulk run are dispatched once regardless of TTL; the estimate counts dispatches after reuse.

## Functional Requirements

- **VALUE-008-FR-01** Identity is an exact hash of the whole request: provider, model, effective effort, system and user content, output contract, generation parameters, and attachment hashes; never similarity.
- **VALUE-008-FR-02** Reuse only successful, contract-valid results; bypass measurement and sampling calls.
- **VALUE-008-FR-03** Each reuse creates its own $0 ledger row linked to the original and counted on the savings axis.
- **VALUE-008-FR-04** Dispatch duplicates inside one bulk run once regardless of TTL; estimate dispatches after reuse.
- **VALUE-008-FR-05** Declare TTL per intent, defaulting to 24 hours; a week is acceptable for a pinned dated model id. Entries also expire when the model's catalogue record changes.

## Acceptance Scenarios

All scenarios are UNPROVEN. Scenarios still marked PROPOSED are design choices, not owner decisions. Use a controlled clock and intercepted production provider transport; a proposed common API interception seam for `adapters.call` is not established as universally wired.

Fixture: provider A/model M, input `hello`, clock T, original provider result exactly `answer: cedar`. The declared test TTL is one hour. Repeating at T + 30 minutes is within that fixture TTL.

- **VALUE-008-AS-01** (previous label: AS-RESULT (approved):) on the repeated call through `adapters.call`, oracle: returned result is exactly `answer: cedar`.
  - Given: A successful fixture call returned `answer: cedar`; the one-hour TTL is still valid.
  - When: Repeat the fixture call.
  - Then: The known result is returned.
  - Oracle: The returned result equals `answer: cedar`.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
  - Core gate: yes
  - Reason: Identical eligible calls must return the known result.
- **VALUE-008-AS-02** (previous label: AS-SEND (approved):) for that same repeat, oracle: total provider sends are exactly one.
  - Given: A successful fixture call was made; its one-hour TTL is still valid.
  - When: Repeat the fixture call.
  - Then: The repeat creates no additional provider send.
  - Oracle: Total provider sends equal one.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
  - Core gate: yes
  - Reason: A reuse must avoid dispatching an identical eligible request.
- **VALUE-008-AS-03** (previous label: AS-LINK:) a reuse creates one ledger row with billed API cost zero and `original_call_id` equal to the original row ID; oracle: that linkage and amount are present. The field name is proposed, not an existing schema claim.
  - Given: An original row and a reused result exist.
  - When: Inspect the reuse ledger row.
  - Then: The reuse is recorded with zero billed API cost and a link to its original.
  - Oracle: One reuse row has billed API cost zero and `original_call_id` equal to the original row ID.
  - Entry point: `ledger read entry point not specified in original scenario`.
  - Proving test: none yet.
- **VALUE-008-AS-04** (previous label: AS-SAVING:) if independently supplied counterfactual cost is 4 units and reuse costs 0 units, oracle: savings is 4 units on the separate savings axis.
  - Given: The counterfactual cost is independently supplied as four units and reuse costs zero units.
  - When: Inspect the savings report.
  - Then: Savings are shown on the separate savings axis.
  - Oracle: The separate savings axis reports four units.
  - Entry point: `guard.decisions_summary` (existing savings summary; reuse integration proposed).
  - Proving test: none yet.
- **VALUE-008-AS-05** (previous label: AS-PROVIDER:) repeat the fixture with provider B instead of A; oracle: B receives one send.
  - Given: The fixture result was created for provider A.
  - When: Repeat the request with provider B.
  - Then: Provider B receives a new send.
  - Oracle: Provider B receives exactly one send.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **VALUE-008-AS-06** (previous label: AS-MODEL:) repeat with model N instead of M; oracle: N receives one send.
  - Given: The fixture result was created for model M.
  - When: Repeat the request with model N.
  - Then: Model N receives a new send.
  - Oracle: Model N receives exactly one send.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **VALUE-008-AS-07** (previous label: AS-IDENTITY:) repeat with changed system text, effort, schema, generation parameter, user text, or attachment bytes, each in a separate run; oracle: each changed request produces one new send.
  - Given: The fixture result exists.
  - When: Repeat separately with changed system text, effort, schema, generation parameter, user text, or attachment bytes.
  - Then: Every changed request is sent anew.
  - Oracle: Each changed request produces one new send.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **VALUE-008-AS-08** (previous label: AS-EXPIRED:) repeat at T + two hours; oracle: a new provider send occurs.
  - Given: The fixture result was created at T with a one-hour TTL.
  - When: Repeat at T + two hours.
  - Then: The expired result is not reused.
  - Oracle: A new provider send occurs.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **VALUE-008-AS-09** (previous label: AS-INVALID:) original stored result fails its declared contract; oracle: the repeat sends anew.
  - Given: The stored original result fails its declared contract.
  - When: Repeat the request.
  - Then: The invalid result is not reused.
  - Oracle: A new provider send occurs.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **VALUE-008-AS-10** (previous label: AS-MEASUREMENT:) two identical measurement or sampling requests in a bulk job; oracle: two sends occur.
  - Given: A bulk job contains two identical measurement or sampling requests.
  - When: Execute the bulk job.
  - Then: Both requests bypass reuse.
  - Oracle: Two provider sends occur.
  - Entry point: `lane_balance.bulk_delegate`.
  - Proving test: none yet.
- **VALUE-008-AS-11** (previous label: AS-BULK:) two identical eligible ordinary requests, persistent TTL disabled and empty cache; oracle: exactly one execution send occurs.
  - Given: A bulk job has two identical eligible ordinary requests, persistent TTL disabled and an empty cache.
  - When: Execute the bulk job.
  - Then: The duplicate requests are dispatched once.
  - Oracle: Exactly one execution send occurs.
  - Entry point: `lane_balance.bulk_delegate`.
  - Proving test: none yet.
- **VALUE-008-AS-12** (previous label: AS-ESTIMATE:) the same two eligible requests and empty cache; oracle: the estimate reports one expected dispatch.
  - Given: There are two identical eligible ordinary requests and an empty cache.
  - When: Estimate the job.
  - Then: The estimate counts one dispatch.
  - Oracle: The estimate reports one expected dispatch.
  - Entry point: `lane_balance.estimate_fan`.
  - Proving test: none yet.
- **VALUE-008-AS-13** (previous label: AS-TTL:) intent Cedar has a one-hour TTL and Maple a two-hour TTL; at T + 90 minutes identical repeats are made separately. Oracle: Cedar misses and Maple hits.
  - Given: Intent Cedar has a one-hour TTL and Maple has a two-hour TTL.
  - When: Repeat identical requests separately at T + 90 minutes.
  - Then: Cedar misses and Maple hits.
  - Oracle: The Cedar repeat misses and the Maple repeat hits.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **VALUE-008-AS-14** (previous label: AS-CATALOG:) change the model catalogue record within the TTL; oracle: the next request sends anew.
  - Given: A cached result is within TTL.
  - When: Change the model catalogue record and repeat the request.
  - Then: The changed record expires the cached result.
  - Oracle: The next request sends anew.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **VALUE-008-AS-15** (previous label: AS-DEFAULT-TTL:) with no per-intent override, a repeat before 24 hours hits and a repeat after 24 hours sends anew.
  - Given: No per-intent TTL override is configured.
  - When: Repeat before and after 24 hours.
  - Then: The earlier repeat hits and the later repeat sends anew.
  - Oracle: The pre-24-hour repeat hits and the post-24-hour repeat sends anew.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **VALUE-008-AS-16** (previous label: AS-CONCURRENT (PROPOSED):) two concurrent eligible identical calls with an empty cache; oracle: one provider send occurs.
  - Given: The cache is empty and two eligible identical calls are concurrent.
  - When: Make both calls concurrently.
  - Then: The calls share one provider dispatch.
  - Oracle: One provider send occurs.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **VALUE-008-AS-17** (previous label: AS-RESTART (PROPOSED):) after a completed original result and restart at T + 30 minutes, oracle: the repeat returns exactly `answer: cedar` without another send.
  - Given: The original fixture result completed, and the process restarts at T + 30 minutes.
  - When: Repeat the request after restart.
  - Then: The cached exact result is returned without another send.
  - Oracle: The repeat returns `answer: cedar` without another send.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **VALUE-008-AS-18** (previous label: AS-CORRUPT (PROPOSED):) an unreadable stored result exists for the fixture; oracle: the caller gets a named cache gap, never fabricated cached output. Recovery policy and whether a new charge is authorized remain open.
  - Given: A stored result for the fixture is unreadable.
  - When: Request reuse.
  - Then: A named cache gap is surfaced without fabricated cached output.
  - Oracle: The caller gets a named cache gap rather than fabricated cached output.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **VALUE-008-AS-19** (previous label: AS-CACHE-FAILURE (PROPOSED):) the cache is unavailable; oracle: the caller receives a named cache failure, rather than silent false reuse. Dispatch policy remains open.
  - Given: The cache is unavailable.
  - When: Request reuse.
  - Then: A named cache failure is surfaced.
  - Oracle: The caller receives a named cache failure rather than silent false reuse.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **VALUE-008-AS-20** (previous label: AS-LONG (PROPOSED):) original response is `start` + 5,000 `x` characters + `end`; oracle: reuse returns every character exactly.
  - Given: The original response is `start` + 5,000 `x` characters + `end`.
  - When: Request reuse.
  - Then: Every response character is returned.
  - Oracle: The reuse result equals the entire original response.
  - Entry point: `adapters.call`.
  - Proving test: none yet.

## Known Gaps

Table columns: | KNOWN GAP | Evidence |


- **VALUE-008-KG-01** | “estimate deduplicates identical inputs while fresh bulk execution does not. Checkpoint keys omit schema/reasoning/images.” | `docs/ARCHITECTURE.md:63`, lane_balance PARTIAL |
- **VALUE-008-KG-02** | “Opt-in exact/embedding-similarity cache and JSONL dedup/population; no TTL or universal call interception. JSONL keys omit much of a full request.” | `docs/ARCHITECTURE.md:244`, semcache PARTIAL |
- **VALUE-008-KG-03** | “vision cache keys use path strings rather than image bytes and can become stale after file replacement.” | `docs/ARCHITECTURE.md:357`, mcp_server PARTIAL |

- **VALUE-008-KG-04** | “callable hashes exclude closure contents.” | `docs/ARCHITECTURE.md:15`, output_contract BUILT caveat |
- **VALUE-008-KG-05** | “Per-intent grouping takes the first nonempty system/schema rather than partitioning heterogeneous contracts.” | `docs/ARCHITECTURE.md:33`, whole_job PARTIAL |
- **VALUE-008-KG-06** | “Stored result JSON is capped at 4,000 bytes and can become unparsable, yielding an empty result.” | `docs/ARCHITECTURE.md:38`, lane_queue PARTIAL |
- **VALUE-008-KG-07** | “A revalidate decision stamps state but does not execute a validation sample itself.” | `docs/ARCHITECTURE.md:41`, job_fingerprint PARTIAL |
- **VALUE-008-KG-08** | “Live oversized prompts are explicitly skipped; historical snippets may lack replayable system/schema evidence.” | `docs/ARCHITECTURE.md:102`, callio PARTIAL |
- **VALUE-008-KG-09** | “Provider acceptance and local persistence are not atomic.” | `docs/ARCHITECTURE.md:103`, batch_tracker PARTIAL |
- **VALUE-008-KG-10** | “Multiple models from the same vendor can collide in vendor-keyed result maps.” | `docs/ARCHITECTURE.md:358`, crossllm PARTIAL |

The queue result citation is a map claim, not established current behavior: `tests/test_lane_queue_result_durability.py:35` and `:116` specify full durable payloads and explicit unreadable/legacy gaps. Reconcile map drift during integration. The proposed strict identity cache is separate from `semcache` wildcard-to-concrete matching (`src/spendguard/manage/admission/semcache.py:143`); `tests/test_semcache_scope_is_consistent.py:31` requires that behavior, so it cannot prove strict identity.

## Open Questions

## Traceability

Source-inspected partial coverage, not executed: `tests/test_queue_content_addressed_dedup.py:39` covers queue dedup/reuse and exclusions; `tests/test_bulk_delegate_keyed_and_estimate.py:76` tests estimates, not executed deduplication; `tests/test_medium_closure_batchB.py:67` covers system-sensitive keys. Universal interception and live concurrency remain unproven.

## Other Context

