# SAFE-004 — Spend Controls

**Status: DRAFT**

## Intent

> *Every spend control is REAL at the moment it matters, or fails LOUD.* A pinned reasoning effort is honored; an unsupported explicitly requested effort is translated to the nearest supported value with a visible warning, and requested and effective (sent) effort are recorded on the call row (never silently dropped); `budget_usd` is a running cap enforced at the CALL DOOR (not just the upfront estimate); a reasoning call is never cut mid-thought before its cost is measured; reasoning tokens are priced as output.

Source: INTENT.md:126–128.

## Decision

**Owner decision, 2026-12-11:** translate an unsupported explicitly requested reasoning effort and run with a visible warning. **Owner decision, 2026-12-11:** record requested and effective effort on the call row with a warning, and estimate using the effective effort. The incident is documented in docs/GUARDRAILS_reasoning_overspend.md.

**Owner decision, 2026-12-15 12:45, 13:02, and 15:06:** retain past records, ship working behavior and simplify iteratively, and keep request-path work within time bounds. Lane gate signatures bind the selected evaluation judge, and dispatch checks the judge again before using an authorization.

## Functional Requirements

- **SAFE-004-FR-01**: Enforce running budgets at the call door; do not cut reasoning mid-thought before measuring its cost; price reasoning tokens as output.
- **SAFE-004-FR-02**: Translate unsupported requested effort, emit a warning, record requested and effective effort on the call row, and use effective effort in the estimate.

## Acceptance Scenarios

All scenarios are **UNPROVEN**. Synthetic rates and amounts are test fixtures. Admission reservations hold projected exposure; completed charges replace reservations, and already-started work is not assumed cancelled.

- **SAFE-004-AS-01** (FR-001; `lane_balance.bulk_delegate`): Cap $1, incurred $0.40, one in-flight reservation $0.35, candidate exposure $0.30: expect zero new sends and a loud refusal. On completion the reserved $0.35 becomes incurred, not an extra $0.35.
  - Given: Cap $1, incurred $0.40, one in-flight reservation $0.35, candidate exposure $0.30.
  - When: Exercise `lane_balance.bulk_delegate`.
  - Then: The observed result matches the oracle.
  - Oracle: zero new sends and a loud refusal. On completion the reserved $0.35 becomes incurred, not an extra $0.35.
  - Entry point: `lane_balance.bulk_delegate`.
  - Proving test: none yet.
  - Core gate: yes
  - Reason: The running budget must prevent admission when in-flight exposure exhausts it.
- **SAFE-004-AS-02** (FR-002; `adapters.call`): Request unsupported `high`, fixture model translates to `medium`: expect one send at `medium`, one warning, a row containing both values, and estimate based on `medium`.
  - Given: Request unsupported `high`, fixture model translates to `medium`.
  - When: Exercise `adapters.call`.
  - Then: The observed result matches the oracle.
  - Oracle: one send at `medium`, one warning, a row containing both values, and estimate based on `medium`.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **SAFE-004-AS-03** (FR-001; `vendor_call.fan_out`): With two jobs already started, a runaway completion reporting 100 input and 200 reasoning/output tokens must finish; at fixture rates $0.001/input and $0.002/output its recorded cost is $0.50. Stop later admissions when budget is exhausted; do not cancel either started job as cost control.
  - Given: With two jobs already started, a runaway completion reporting 100 input and 200 reasoning/output tokens must finish; at fixture rates $0.001/input and $0.002/output its recorded cost is $0.50. Stop later admissions when budget is exhausted; do not cancel either started job as cost control.
  - When: Exercise `vendor_call.fan_out`.
  - Then: The observed result matches the oracle.
  - Oracle: With two jobs already started, a runaway completion reporting 100 input and 200 reasoning/output tokens must finish; at fixture rates $0.001/input and $0.002/output its recorded cost is $0.50. Stop later admissions when budget is exhausted; do not cancel either started job as cost control.
  - Entry point: `vendor_call.fan_out`.
  - Proving test: none yet.
  - Core gate: yes
  - Reason: Already-started reasoning must finish and be accounted for.
- **SAFE-004-AS-04** (FR-001; `adapters.call`): A fixture completion reports 10 visible output and 90 reasoning tokens at $0.002/output token and no input charge; expect one $0.20 output charge, without double counting reasoning.
  - Given: A fixture completion reports 10 visible output and 90 reasoning tokens at $0.002/output token and no input charge.
  - When: Exercise `adapters.call`.
  - Then: The observed result matches the oracle.
  - Oracle: one $0.20 output charge, without double counting reasoning.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **SAFE-004-AS-05** (FR-002; `adapters.call`): A model supporting pinned `high` receives exactly `high` on one provider send; no translation warning is emitted.
  - Given: A model supporting pinned `high` receives exactly `high` on one provider send; no translation warning is emitted.
  - When: Exercise `adapters.call`.
  - Then: The observed result matches the oracle.
  - Oracle: A model supporting pinned `high` receives exactly `high` on one provider send; no translation warning is emitted.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **SAFE-004-AS-06** (FR-002; `adapters.call`, governed SDK call, `lane_balance.bulk_delegate`): With the same model and effective `medium` effort, all three paths send `medium`; cold and warm estimate fixtures use that same effective effort.
  - Given: With the same model and effective `medium` effort, all three paths send `medium`; cold and warm estimate fixtures use that same effective effort.
  - When: Exercise `adapters.call`.
  - Then: The observed result matches the oracle.
  - Oracle: With the same model and effective `medium` effort, all three paths send `medium`; cold and warm estimate fixtures use that same effective effort.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **SAFE-004-AS-07** (DELIVERY-007 output-budget guarantee; `subscription_exec.run_prompt`, `antigravity_exec.run_prompt`, `kimi_exec.run_prompt`): For each executor separately, model published ceiling 1000 and caller max_tokens 100 yields a wire ceiling of 1000 or a loud refusal before send. Effort translation does not discharge this oracle.
  - Given: For each executor separately, model published ceiling 1000 and caller max_tokens 100 yields a wire ceiling of 1000 or a loud refusal before send. Effort translation does not discharge this oracle.
  - When: Exercise `subscription_exec.run_prompt`.
  - Then: The observed result matches the oracle.
  - Oracle: For each executor separately, model published ceiling 1000 and caller max_tokens 100 yields a wire ceiling of 1000 or a loud refusal before send. Effort translation does not discharge this oracle.
  - Entry point: `subscription_exec.run_prompt`.
  - Proving test: none yet.
- **SAFE-004-AS-08** (FR-002; same three executors): Each executor independently sends supported `medium`, or translates an unsupported effort with the owner-confirmed warning and row values; it never silently drops effort.
  - Given: Each executor independently sends supported `medium`, or translates an unsupported effort with the owner-confirmed warning and row values; it never silently drops effort.
  - When: Exercise `subscription_exec.run_prompt, antigravity_exec.run_prompt, kimi_exec.run_prompt`.
  - Then: The observed result matches the oracle.
  - Oracle: Each executor independently sends supported `medium`, or translates an unsupported effort with the owner-confirmed warning and row values; it never silently drops effort.
  - Entry point: `subscription_exec.run_prompt, antigravity_exec.run_prompt, kimi_exec.run_prompt`.
  - Proving test: none yet.
- **SAFE-004-AS-09** — PROPOSED (host-wide pool; broker client): With fixture capacity one, a broker failure while the slot is occupied yields zero additional grants and a surfaced failure. Host-wide pool semantics are wider than FR-001's dollar budget.
  - Given: With fixture capacity one, a broker failure while the slot is occupied yields zero additional grants and a surfaced failure. Host-wide pool semantics are wider than FR-001's dollar budget.
  - When: Exercise `broker client`.
  - Then: The observed result matches the oracle.
  - Oracle: With fixture capacity one, a broker failure while the slot is occupied yields zero additional grants and a surfaced failure. Host-wide pool semantics are wider than FR-001's dollar budget.
  - Entry point: `broker client`.
  - Proving test: none yet.
- **SAFE-004-AS-10** (SAFE-002-FR-002): Under required enforcement a gate internal error blocks before the provider send; propagation across separate processes is still to be designed. Stream accounting belongs to its accounting requirement.
  - Given: Under required enforcement a gate internal error blocks before the provider send; propagation across separate processes is still to be designed. Stream accounting belongs to its accounting requirement.
  - When: Exercise `governed provider call`.
  - Then: The observed result matches the oracle.
  - Oracle: Under required enforcement a gate internal error blocks before the provider send; propagation across separate processes is still to be designed. Stream accounting belongs to its accounting requirement.
  - Entry point: `governed provider call`.
  - Proving test: none yet.

Consensus, heterogeneous contracts and soft-deadline observer wiring are separate concerns: see DELIVERY-001 and SAFE-002; an unwired observer cannot prove call-door budget enforcement. Unknown price or quota cannot be assumed to establish numerical room. Existing gate overrides and cap scopes must be explicit in each scenario.

## Known Gaps

Table columns: | Architecture | Quoted status and gap |


- **SAFE-004-KG-01** | docs/ARCHITECTURE.md:14 `vendor_call` | PARTIAL — Typed facade, contracts, deadlines, transient retries, fan-out and model-serving discovery. A timed-out worker can finish and bill later; fan cost checks do not reserve all in-flight cost. `consensus` counts successful replies, not semantic agreement. |
- **SAFE-004-KG-02** | docs/ARCHITECTURE.md:33 `whole_job` | PARTIAL — Shared-horizon, urgency-aware whole-job planning and execution, priced budget checks, checkpointed realtime bulk delegation and persisted batch handles. Batch leg is OpenAI only; submission failure/unsupported vendors fall back to realtime with reporting. Per-intent grouping takes the first nonempty system/schema rather than partitioning heterogeneous contracts. |
- **SAFE-004-KG-03** | docs/ARCHITECTURE.md:63 `lane_balance` | PARTIAL — Confirmed substitutes, load balancing, prompt adaptations, optional bandit routing and checkpointed bulk delegation. Bulk supports keyed results, schemas, governor capacity, pins, vision API calls, free-lane hedging and batch-on-miss. Caps are checked between chunks; in-flight chunks can overshoot. Empty confined arms widen defaults; estimate deduplicates identical inputs while fresh bulk execution does not. Checkpoint keys omit schema/reasoning/images. |
- **SAFE-004-KG-04** | docs/ARCHITECTURE.md:80 `codex_daemon_broker` | PARTIAL — Unix-socket broker shares the pool across local clients; connection failure can use a local pool rather than preserving a single host-wide cap. |
- **SAFE-004-KG-05** | docs/ARCHITECTURE.md:82 `subscription_exec` | PARTIAL — Claude CLI execution with neutral cwd, sanitized environment and usage accounting. Accepted reasoning/max-token arguments are not forwarded. |
- **SAFE-004-KG-06** | docs/ARCHITECTURE.md:83 `antigravity_exec` | PARTIAL — Gemini `agy` JSON execution and cached quota/reset handling. Binary availability does not establish auth; reasoning/max-token controls are not enforced. |
- **SAFE-004-KG-07** | docs/ARCHITECTURE.md:84 `kimi_exec` | PARTIAL — Default warm ACP execution with cold CLI handling for known pinned aliases. Reasoning/max-token arguments are ignored; usage can be estimated or unknown. |
- **SAFE-004-KG-08** | docs/ARCHITECTURE.md:143 `gate` | PARTIAL — SDK interception for OpenAI/Anthropic realtime, Responses, embeddings, batches and streaming, plus budgets, explicit refusals, external-cost gate and accepted-batch booking. Incidental errors can fail open. `require()` proves at least one patch when SDKs are present, not every surface; no installed SDK passes vacuously. Unknown prices are loudly recorded as unpriced zero, not invented. Abandoned streams and fine-tuning training cost are not fully captured. |
- **SAFE-004-KG-09** | docs/ARCHITECTURE.md:189 `models` | PARTIAL — Shared generation/reasoning parameter authority, effort observations and confirmed error healing. Persisted facts can be applied before verification; family-pattern seeds are existing implementation, not measured proof. |
- **SAFE-004-KG-10** | docs/ARCHITECTURE.md:362 `escalation_ladder` | PARTIAL — Relative escalation and confirmed zero-billable cancellation helpers; not wired as an active soft-deadline observer. |

- **SAFE-004-KG-11** | `docs/ARCHITECTURE.md:32` | “BUILT — Explicit storm submission plus default governed realtime and OpenAI/Anthropic batch executors, keyed collection and bounded polling. Optional durable batch executor adopts handles through the tracker; it is not the default and does not carry system/reasoning parameters.” |
- **SAFE-004-KG-12** | `docs/ARCHITECTURE.md:51` | “PARTIAL — Measured per-call quota cost, overage avoidance and plan-fraction preflight. Unknown quota can skip checks, so this is not universal fail-closed quota enforcement.” |
- **SAFE-004-KG-13** | `docs/ARCHITECTURE.md:105` | “PARTIAL — Fresh estimate/test/eval evidence tied to contract and data signatures, realtime checks, latency/output learning and runaway checks. Default mode warns rather than blocks. Evaluation clips evidence to its first 12,000 characters with notice, so is not whole-evidence judging.” |
- **SAFE-004-KG-14** | `docs/ARCHITECTURE.md:124` | “The gate's daily/monthly check and workload ledger recording require `budget.backend=sqlite` (`src/spendguard/manage/admission/gate.py:612`, `src/spendguard/manage/admission/gate.py:651`). `budget.exceeded` checks the resource class's daily then monthly sub-caps **before** total daily then monthly caps. Its local total currently sees the LLM ledger; combined LLM/compute reporting is composed elsewhere, so this is not a transactional combined-resource hard ceiling (`src/spendguard/manage/admission/budget.py:848`). Compute controls are alert/soft checks and never kill running jobs (`src/spendguard/manage/admission/budget.py:848`).” |
- **SAFE-004-KG-15** | `docs/ARCHITECTURE.md:147` | “PARTIAL — PreToolUse protection for recognized raw Codex shell execution and Agent/Task invocations, using cached weekly headroom. Unknown cap blocks absent override; internal errors fail open.” |
- **SAFE-004-KG-16** | `docs/ARCHITECTURE.md:148` | “PARTIAL — Whole-task cached agentic near-cap spawn judgment, denial and delegation guidance; visible fail-open on internal failure.” |
- **SAFE-004-KG-17** | `docs/ARCHITECTURE.md:158` | “Ledger connections use WAL and thread-local pooling. Cross-connection work must commit in phases to avoid holding one writer while another connection attempts to write the same file; history reconstruction documents this ordering explicitly (`src/spendguard/store/configuration/ledger_connection.py:642`, `src/spendguard/store/configuration/ledger_connection.py:694`, `src/spendguard/analyze/learning/history.py:149`). These phases are not an atomic multi-module transaction. Daily/monthly caps remain **check-then-record**: concurrent processes can each pass before another records, allowing overshoot. High-volume realtime usage also incurs per-call ledger writes and shared SQLite writer contention; pooling reduces connection overhead but does not remove these limits (`src/spendguard/manage/admission/gate.py:612`, `src/spendguard/manage/admission/gate.py:787`, `src/spendguard/manage/admission/gate.py:1477`).” |
- **SAFE-004-KG-18** | `docs/ARCHITECTURE.md:187` | “PARTIAL — Layered curated/user/synced pricing, provenance, normalization, token/unit/batch cost, catalog/live/learned ceilings and freshness checks. Unknown cost produces zero plus explicit unpriced tracking. Automatic semantic catalog mapping is a STUB returning None.” |
- **SAFE-004-KG-19** | `docs/ARCHITECTURE.md:227` | “Internal calls labelled through `calls.context(intent="spendguard:…")` are recognized by the `spendguard:` prefix. Batch `_meta_gate` and realtime precheck/accounting route them to the separate daily meta cap and `kind='meta'` accounting, rather than workload caps. `budget.record_meta` tags project `llm-spendguard` in the canonical ledger: “separate meta ledger” means a separate accounting axis, not a separate database (`src/spendguard/manage/admission/budget.py:646`, `src/spendguard/manage/admission/budget.py:646`, `src/spendguard/manage/admission/budget.py:646`, `src/spendguard/manage/admission/budget.py:646`). `GATE_ALLOW` is an explicit meta-cap override too. This contract depends on labelling; it does not prove every internal call site is labelled.” |
- **SAFE-004-KG-20** | `docs/ARCHITECTURE.md:390` | “Codex pool admission hardening exists; broker failure/local fallback weakens a strict host-wide-cap guarantee.” |
- **SAFE-004-KG-21** | `docs/ARCHITECTURE.md:393` | “Bulk/checkpoint budgeting and schema/image/reasoning identity have the limitations listed above; timeout does not imply cancellation or zero bill.” |
- **SAFE-004-KG-22** | `docs/ARCHITECTURE.md:394` | “Semantic pricing-name mapping is a stub; semantic freeform insight validation and residual LLM retag execution remain absent. Soft-deadline cancellation/escalation helpers are not integrated into an active observer.” |

## Open Questions

## Traceability

Non-string context intents are unattributed for admission, not estimation errors: realtime and batch still perform their price and budget checks. The recording-off proof exercises integer and list contexts and unknown prices. This supports the owner's 2026-12-15 13:02 instruction to ship working behavior and 15:06 instruction to keep tests within their time bounds.

The recording-off intent-cap proof gives each queued scenario its own existing child timeout; queue wait does not consume another scenario's allowance. The isolated runner's file budget still applies. `tests/test_intent_cap_scenario_deadline.py` exercises this with synchronized workers. This supports the owner's 2026-12-15 13:02 instruction to ship working behavior and 15:06 instruction to keep tests within their time bounds.

The runner timeout probe reserves or inherits its host slot before starting its watchdog and passes the slot into its nested runner. The descendant pipe-collection bound remains unchanged, including when the pool has only one slot. `tests/test_host_test_subprocess_slots.py` exercises that admission contract. This supports the owner’s 2026-12-15 13:02 instruction to ship working behavior and 15:06 instruction to keep tests within their time bounds.

The enclosing slot-inheritance probe allows the nested file's own budget and timeout cleanup in addition to worker bootstrap; a bootstrap-only deadline cannot bound the entire nested run. The enclosing isolated file budget still applies.

Partial evidence: `tests/test_budget_running_cap.py:38–46` permits six $0.10 calls against a $0.50 cap and cannot prove strict admission; `tests/test_fan_budget_and_resolver_parse.py:65–75` covers zero-budget first refusal only. `tests/test_effort_pin_honored_or_refused.py:79–108,121–127` and `tests/test_effort_path_independent.py:75–109` cover pins, translation and path parity; `tests/test_runaway_breaker.py:122–131` checks completed runaway recording. None establishes all scenarios. SAFE-001 uses the same reservation/incurred distinction. The at-least-one-patch assertion quoted at architecture line 143 is stale; see SAFE-002.

## Other Context

### Located cross-check findings

- FR-001: complete reasoning and output-token pricing omitted; see FR-001 and AS-003/004.
- Old G82–84: effort translation wrongly substitutes for output ceiling; see AS-007/008.
- Decision: owner confirmation settles effort row and estimate details; SAFE-002 error policy is decided.
- Old scenarios: budget, contracts, resolver and observer oracles mismapped; see AS-001–010.
- KNOWN GAP: quota, fail-open, pricing and cap-scope caveats omitted; see cited rows.
- Traceability: permissive budget test and partial pin, parity and runaway evidence omitted; see Traceability.


### Documents to correct

INTENT.md:126–127 was corrected to reflect the owner decision on effort translation and recording; estimation uses the effective effort (FR-02).
