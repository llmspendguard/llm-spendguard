# DELIVERY-003: Whole-job execution

## Intent

**Status: DRAFT.** INTENT.md:140-141: “hand spendguard the job set + goal; it plans, budget-gates, executes, returns”.

## Decision

Owner decision, 2026-12-11: a whole job without a budget runs after an estimate is shown.

## Functional Requirements

- **DELIVERY-003-FR-01**: Given jobs and a goal, plan capability-aware routes, estimate, budget-gate and execute. Account for every submitted ID with a result, pending handle, failure, refusal or deliberate-stop disposition; collect pending work eventually where applicable. A stop is not a successful result (SAFE-005).
  Batch JSONL input and output records are delimited only by newline, including streamed output; Unicode line separators within JSON strings remain part of the record. Splitting takes linear work and buffers at most a chunk and the longest record; transcript readers stream all records while retaining text-mode newline translation and ignoring undecodable bytes. Owner 2026-12-15 12:45, 13:02 and 15:06: retain records, ship working behavior and complete efficiency work within time bounds.
- **DELIVERY-003-FR-02**: A supplied `budget_usd` is a running cap enforced at the call door, in addition to refusing an upfront estimate above the cap (INTENT.md:126–128).
- **DELIVERY-003-FR-03**: For no budget, show an observable estimate event to the caller before the first dispatch and then run. This applies to human CLI, agent MCP `spendguard_run_jobs`, and Python `run_jobs`; a result returned only after dispatch does not establish predispatch display.
- **DELIVERY-003-FR-04**: A Z.ai attempt's deadline bounds the whole call, including name lookup, TCP connection, TLS handshake and response body reads. On expiry, return the typed deadline refusal with the applied deadline, basis and attempt count, release the caller's slot exactly once, and do not mark the lane unhealthy. Close the registered socket to interrupt connection, handshake or reads. Name lookup cannot be interrupted; an abandoned lookup worker must close any socket registered after expiry before it sends. Completion and expiry have one lock-protected winner. An attempt that may have sent a request is not automatically retried, since it may have incurred a charge. Preserve the established HTTP, proxy, TLS, error, rate-limit and usage behavior. Owner 2026-12-15 13:02 (ship working behaviour, simplify iteratively) and 15:06 (complete time and space efficiencies within time bounds).

## Acceptance Scenarios

- **DELIVERY-003-AS-07** (AS-zai-whole-call-deadline — UNPROVEN:)
  - Given: A local Z.ai-compatible endpoint trickles a body, delays connection, stalls TLS, or holds name lookup past the applied deadline.
  - When: An attempt reaches its deadline.
  - Then: The caller returns the deadline refusal within the deadline and configured grace, closes the registered socket, releases its slot once, and does not retry a possibly billed request or cool the lane.
  - Oracle: The server observes EOF for an established connection; a lookup released after expiry sends nothing. A steady stream completing inside the deadline succeeds with its normal response and usage. Refusal includes `applied_deadline_s`, `deadline_basis` and `deadline_attempts`.
  - Entry point: Z.ai lane adapter
  - Proving test: `tests/test_zai_whole_call_deadline.py` (partial: transport and adapter scenarios)

- **DELIVERY-003-AS-01** (AS-plan — UNPROVEN:)
  - Given: Jobs A and B have distinct supplied schema contracts and goal G.
  - When: `run_jobs` plans the jobs.
  - Then: The plan preserves each job and its contract.
  - Oracle: The plan retains both IDs and their original contracts and chooses only capable routes.
  - Entry point: `run_jobs`
  - Proving test: none yet
  - Core gate: yes
  - Reason: A plan that loses a job or contract cannot execute the submitted whole job.

- **DELIVERY-003-AS-02** (AS-estimate-event — UNPROVEN:)
  - Given: Job A has no budget and a fixture estimate of $0.40.
  - When: Each of CLI `run-jobs`, MCP `spendguard_run_jobs` and Python `run_jobs` submits A.
  - Then: The estimate is observable before execution.
  - Oracle: The caller observes $0.40 before first provider dispatch; A executes once and returns its result.
  - Entry point: CLI `run-jobs`, MCP `spendguard_run_jobs`, Python `run_jobs`
  - Proving test: none yet

- **DELIVERY-003-AS-03** (AS-estimate-refusal — UNPROVEN:)
  - Given: Jobs A and B are estimated at $0.60 each and the budget is $1.00.
  - When: `run_jobs` processes the jobs.
  - Then: The over-budget job is refused before execution.
  - Oracle: It refuses before dispatch, with zero provider sends and refusal dispositions for both IDs.
  - Entry point: `run_jobs`
  - Proving test: none yet
  - Core gate: yes
  - Reason: Dispatching a job above its budget breaks the budget-gated whole-job guarantee.

- **DELIVERY-003-AS-04** (AS-call-door — UNPROVEN:)
  - Given: The budget is $1.00, projected cost is $0.40 per job and actual first-job cost is $0.80.
  - When: `run_jobs` processes A and B.
  - Then: The running budget is enforced before B is dispatched.
  - Oracle: It admits A, rejects B at the call door, reports A’s result and B’s refusal, and sends B zero times.
  - Entry point: `run_jobs`
  - Proving test: none yet

- **DELIVERY-003-AS-05** (AS-collection — UNPROVEN:)
  - Given: Jobs A and B are submitted as an asynchronous batch.
  - When: `run_jobs` executes and `collect_jobs` later collects the batch.
  - Then: The pending batch can be collected without resubmission.
  - Oracle: Both are initially pending with a durable handle; collection reports A success and B failure exactly once without resubmission.
  - Entry point: `run_jobs`, `collect_jobs`
  - Proving test: none yet

- **DELIVERY-003-AS-06** (AS-stop — UNPROVEN:)
  - Given: Job A returns a deliberate stop before B starts.
  - When: `run_jobs` processes the jobs.
  - Then: The deliberate stop halts the remaining work.
  - Oracle: It reports A non-ok and B stopped or refused, makes zero calls for B and does not claim both succeeded.
  - Entry point: `run_jobs`
  - Proving test: none yet

## Known Gaps

- **DELIVERY-003-KG-01** `docs/ARCHITECTURE.md:33`: “PARTIAL — Shared-horizon, urgency-aware whole-job planning and execution, priced budget checks, checkpointed realtime bulk delegation and persisted batch handles. Batch leg is OpenAI only; submission failure/unsupported vendors fall back to realtime with reporting. Per-intent grouping takes the first nonempty system/schema rather than partitioning heterogeneous contracts.”
- **DELIVERY-003-KG-02** `docs/ARCHITECTURE.md:37`: “PARTIAL — SQLite cross-process second/minute request/token reservations and deadlines; oversized requests run alone. Some SQLite infrastructure errors fail open. This is admission accounting, not durable job ownership.”
- **DELIVERY-003-KG-03** `docs/ARCHITECTURE.md:38`: “PARTIAL — Separate SQLite durable lease queue: fingerprint deduplication, completed-result reuse, priority/deadline/retry/lease expiry, batch ownership and adoption, pause/recovery, archival purge and migration. Saturation parks without burning attempts. Predictive batch offload defaults off. Stored result JSON is capped at 4,000 bytes and can become unparsable, yielding an empty result.”
- **DELIVERY-003-KG-04** `docs/ARCHITECTURE.md:51`: “PARTIAL — Measured per-call quota cost, overage avoidance and plan-fraction preflight. Unknown quota can skip checks, so this is not universal fail-closed quota enforcement.”
- **DELIVERY-003-KG-05** `docs/ARCHITECTURE.md:55`: “PARTIAL — Cached quota/overage risk, health/auth/cooldown-aware alternatives and confirmed substitutes. Actual cap refusal does not invent an alternate; unknown auth is not always rejected, and an auth-over-quota setting is unused.”
- **DELIVERY-003-KG-06** `docs/ARCHITECTURE.md:63`: “PARTIAL — Confirmed substitutes, load balancing, prompt adaptations, optional bandit routing and checkpointed bulk delegation. Bulk supports keyed results, schemas, governor capacity, pins, vision API calls, free-lane hedging and batch-on-miss. Caps are checked between chunks; in-flight chunks can overshoot. Empty confined arms widen defaults; estimate deduplicates identical inputs while fresh bulk execution does not. Checkpoint keys omit schema/reasoning/images.”
- **DELIVERY-003-KG-07** `docs/ARCHITECTURE.md:80`: “PARTIAL — Unix-socket broker shares the pool across local clients; connection failure can use a local pool rather than preserving a single host-wide cap.”
- **DELIVERY-003-KG-08** `docs/ARCHITECTURE.md:82`: “PARTIAL — Claude CLI execution with neutral cwd, sanitized environment and usage accounting. Accepted reasoning/max-token arguments are not forwarded.”
- **DELIVERY-003-KG-09** `docs/ARCHITECTURE.md:83`: “PARTIAL — Gemini `agy` JSON execution and cached quota/reset handling. Binary availability does not establish auth; reasoning/max-token controls are not enforced.”
- **DELIVERY-003-KG-10** `docs/ARCHITECTURE.md:84`: “PARTIAL — Default warm ACP execution with cold CLI handling for known pinned aliases. Reasoning/max-token arguments are ignored; usage can be estimated or unknown.”
- **DELIVERY-003-KG-11** `docs/ARCHITECTURE.md:102`: “PARTIAL — Captured prompt/output samples, provider-history recovery, batch status and keyed OpenAI/Anthropic collection. Live oversized prompts are explicitly skipped; historical snippets may lack replayable system/schema evidence. `batch_status` is OpenAI-only.”
- **DELIVERY-003-KG-12** `docs/ARCHITECTURE.md:103`: “PARTIAL — Durable pre-submit manifests, lease IDs, orphan adoption and terminal completeness proofs, preventing accepted batch rebuy. Provider acceptance and local persistence are not atomic. Polling calls the OpenAI-only status helper even for Anthropic, leaving that path erroneous until expiry.”
- **DELIVERY-003-KG-13** `docs/ARCHITECTURE.md:105`: “PARTIAL — Fresh estimate/test/eval evidence tied to contract and data signatures, realtime checks, latency/output learning and runaway checks. Default mode warns rather than blocks. Evaluation clips evidence to its first 12,000 characters with notice, so is not whole-evidence judging.”
- **DELIVERY-003-KG-14** `docs/ARCHITECTURE.md:143`: “PARTIAL — SDK interception for OpenAI/Anthropic realtime, Responses, embeddings, batches and streaming, plus budgets, explicit refusals, external-cost gate and accepted-batch booking. Incidental errors can fail open. `require()` proves at least one patch when SDKs are present, not every surface; no installed SDK passes vacuously. Unknown prices are loudly recorded as unpriced zero, not invented. Abandoned streams and fine-tuning training cost are not fully captured.”
- **DELIVERY-003-KG-15** `docs/ARCHITECTURE.md:187`: “PARTIAL — Layered curated/user/synced pricing, provenance, normalization, token/unit/batch cost, catalog/live/learned ceilings and freshness checks. Unknown cost produces zero plus explicit unpriced tracking. Automatic semantic catalog mapping is a STUB returning None.”
- **DELIVERY-003-KG-16** `docs/ARCHITECTURE.md:189`: “PARTIAL — Shared generation/reasoning parameter authority, effort observations and confirmed error healing. Persisted facts can be applied before verification; family-pattern seeds are existing implementation, not measured proof.”
- **DELIVERY-003-KG-17** `docs/ARCHITECTURE.md:369`: “`run_jobs` plans without its execution budget; delegate supports estimate; bakeoff/vision estimate absent a budget.”
- **DELIVERY-003-KG-18** `docs/ARCHITECTURE.md:14`: “PARTIAL — Typed facade, contracts, deadlines, transient retries, fan-out and model-serving discovery. A timed-out worker can finish and bill later; fan cost checks do not reserve all in-flight cost. `consensus` counts successful replies, not semantic agreement.”
- **DELIVERY-003-KG-19** `docs/ARCHITECTURE.md:31`: “BUILT — Default-on registry connecting eligible adapter calls to shared coalescers. Registry keys include vendor/model/intent/reasoning/system hash, not horizon; unknown rates decline coalescing. Pre-enqueue failure can fall through; post-enqueue ownership is authoritative to avoid rebuying. Busy registry capacity is soft and Future waiting has no separate timeout.”
- **DELIVERY-003-KG-20** `docs/ARCHITECTURE.md:32`: “BUILT — Explicit storm submission plus default governed realtime and OpenAI/Anthropic batch executors, keyed collection and bounded polling. Optional durable batch executor adopts handles through the tracker; it is not the default and does not carry system/reasoning parameters.”
- **DELIVERY-003-KG-21** `docs/ARCHITECTURE.md:388`: “Durable queues, admission windows and whole-job planning are separate built mechanisms. Queue result truncation and mixed-contract whole-job grouping need explicit design attention.”
- **DELIVERY-003-KG-22** `docs/ARCHITECTURE.md:389`: “Anthropic submit/collect exists, but whole-job batch execution is OpenAI-only and tracker polling is not provider-correct throughout. Optional durable storm execution is not default wiring.”
- **DELIVERY-003-KG-23** `docs/ARCHITECTURE.md:393`: “Bulk/checkpoint budgeting and schema/image/reasoning identity have the limitations listed above; timeout does not imply cancellation or zero bill.”

## Open Questions

None recorded.

## Traceability

**CONTRADICTS:** `whole_job.py:508–509` and `tests/test_whole_job.py:164–174` require a CLI budget; `src/spendguard/interface/mcp_server.py:728–742` returns an estimate without execution when no budget is supplied. Python `src/spendguard/manage/routing/whole_job.py:265–266,309–340` returns its estimate after dispatch, not observably before it. Partial coverage: `tests/test_whole_job.py:64–162`, `tests/test_whole_job_schema_capability.py:80–147,160–224`, `tests/test_scoped_budget_ceiling.py:47–88,105–114`, `tests/chaos/never_lose_work_faults.py:46–68`; none proves all surfaces.

## Other Context

Owner 2026-12-15 13:02 (ship working behaviour, simplify iteratively) and 15:06 (complete time and space efficiencies): settlement callbacks use a bounded worker pool with a FIFO waiting queue; saturation never discards a callback. A delayed callback cannot hold the fan indefinitely. Outstanding callbacks (running and queued) are reported as `settlement_backlog` with count and oldest age in affected fan results and process-local routing and MCP health; doctor and tiers display a nonempty backlog in their own process. A queued callback remains process-local and cannot survive process exit.

Owner 2026-12-15 12:45 (retain past work; drop unfinished work only after 24 hours), 13:02 and 15:06: admission is an at-most-once transition across lane fallback, hedges, retries, batch submission and queue recovery. A queue row records admission durably before provider dispatch; an expired admitted row is settled as failed rather than dispatched again. Settlement-write failures remain admitted and are reported. A timed-out daemon write or turn discards the worker. Never-admitted timeouts identify dispatch saturation and its reason. Each settlement callback has a deadline; expired callback threads are replaced up to a configured abandoned-thread cap, after which health is red and further callbacks wait rather than being dropped.

That at-most-once boundary prevents another send when execution may have occurred. A definitive provider validation rejection permits the existing parameter or reasoning self-heal to retry, while a post-send timeout does not. For a terminal batch, a row definitively absent from successfully collected results may be requeued; a result, missing collection evidence, or an unknown outcome does not authorize another purchase. Proving tests: `tests/test_admitted_rejection_retry_scope.py` and `tests/test_batch_tracker.py`.

Each settlement callback has its own exception boundary: an ordinary exception is recorded on that task's row and does not prevent subsequent callbacks from running. Proving test: `tests/test_lane_fan_settlement_bound.py`.
Owner 2026-12-15 13:02 (ship working behaviour, simplify iteratively) and 15:06 (complete time and space efficiencies within time bounds): lane health sweeps and remediation preserve observed failure causes in observation order, without duplicates, across CLI, Python and MCP responses. A deadline adds its cause to failures already observed, including during reconciliation; it must not erase a clipped probe failure.

Owner 2026-12-15 13:02 (ship working behaviour, simplify iteratively) and 15:06 (complete the time and space efficiencies within time bounds): comprehension must route an unpinned request through each eligible lane's declared model, surface every refusal with an example, and persist failed as well as successful task results. An explicitly blank question is invalid and the CLI identifies the question used. Item deadlines must account for input size and lane throughput within a declared configuration bound; timeout is a reported gap, not a silent success.

The architecture claim at line 38 conflicts with `src/spendguard/manage/token_operations/lane_queue.py:234` and `tests/test_lane_queue_result_durability.py:35`, which store and retrieve full payloads; deployed behavior remains unverified.
The line 33 mixed-contract claim conflicts with `src/spendguard/manage/routing/whole_job.py:387` and `tests/test_whole_job_contract_isolation.py:67`, which forward and test per-job contracts; deployed behavior remains unverified.
