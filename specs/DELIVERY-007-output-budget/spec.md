# DELIVERY-007 — Output Budget

**Status: DRAFT**

## Intent

> *spendguard OWNS the output budget.* The caller's `max_tokens` is IGNORED; the budget is the model's published ceiling, never below the 32K floor unless a lower one is authoritatively published — ONE home across every send path. The silent-truncation class is killed at the root.

Source: INTENT.md:121–123.

## Decision

No additional owner decision is recorded for this guarantee.

## Functional Requirements

- **DELIVERY-007-FR-01** FR-001: Ignore caller output caps on every send path and use the model's published ceiling, with a 32K floor except where an authoritative lower ceiling exists. Use one shared policy and prevent silent truncation (INTENT.md:121–123).
- **DELIVERY-007-FR-02** Effort translation and deadline-cut reasoning belong to SAFE-004; unknown-price batch refusal and unpriced single calls belong to pricing/estimate specs, pursuant to Owner decisions, 2026-12-11. Neither substitutes for output enforcement.

## Acceptance Scenarios

- **DELIVERY-007-AS-01** (previous label: AS-API — UNPROVEN:) `adapters.call` with authoritative ceiling 64,000 and caller maximum 100 emits an output control of 64,000, observed at the provider boundary.
  - Given: An authoritative output ceiling is 64,000 and the caller maximum is 100.
  - When: Call adapters.call.
  - Then: The emitted provider control is 64,000.
  - Oracle: The provider-boundary output control equals 64,000.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
  - Core gate: yes
  - Reason: It proves the caller cannot silently reduce the model output budget.
- **DELIVERY-007-AS-02** (previous label: AS-SDK — UNPROVEN:) Through gated SDK send, for each suggest, off, opt-out and apply mode, caller maximum 100 and authoritative ceiling 64,000 produce wire maximum 64,000; an absent caller maximum also produces 64,000.
  - Given: The authoritative ceiling is 64,000 with a caller maximum of 100 or no caller maximum.
  - When: Send through the gated SDK in each suggest, off, opt-out and apply mode.
  - Then: Each wire maximum is 64,000.
  - Oracle: The provider-boundary maximum equals 64,000 for each case.
  - Entry point: `gated SDK send`.
  - Proving test: none yet.
  - Core gate: yes
  - Reason: It covers enforcement at the governed SDK entry point.
- **DELIVERY-007-AS-03** (previous label: AS-floor — UNPROVEN:) With unknown model ceiling and a fixture backstop of 32,000, the send control is at least 32,000; with an authoritative ceiling of 16,000 it is 16,000.
  - Given: One model ceiling is unknown with a 32,000 backstop; another has an authoritative ceiling of 16,000.
  - When: Send using each model ceiling.
  - Then: The unknown-ceiling control is at least 32,000 and the known lower ceiling is 16,000.
  - Oracle: The two emitted controls satisfy those respective values.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **DELIVERY-007-AS-04** (previous label: AS-poison — UNPROVEN:) With authoritative ceiling 64,000 and an unverified learned ceiling 100, the emitted control is 64,000; the learned value cannot silently lower it.
  - Given: The authoritative ceiling is 64,000 and an unverified learned ceiling is 100.
  - When: Send a request.
  - Then: The emitted control remains 64,000.
  - Oracle: The emitted output control equals 64,000.
  - Entry point: `adapters.call`.
  - Proving test: none yet.
- **DELIVERY-007-AS-05** (previous label: AS-batch — UNPROVEN:) `submit.submit_chat_tasks` receives ceiling 64,000 and caller maximum 100; the batch request contains output control 64,000.
  - Given: The model ceiling is 64,000 and caller maximum is 100.
  - When: Call submit.submit_chat_tasks.
  - Then: The batch request uses 64,000.
  - Oracle: The batch request output control equals 64,000.
  - Entry point: `submit.submit_chat_tasks`.
  - Proving test: none yet.
- **DELIVERY-007-AS-06** (previous label: AS-G82 — UNPROVEN:) `subscription_exec.run_prompt` receives ceiling 64,000 and caller maximum 100; the actual execution enforces 64,000. Effort translation is independently specified in SAFE-004.
  - Given: The model ceiling is 64,000 and caller maximum is 100.
  - When: Call subscription_exec.run_prompt.
  - Then: Actual execution enforces 64,000.
  - Oracle: The execution enforces an output ceiling of 64,000.
  - Entry point: `subscription_exec.run_prompt`.
  - Proving test: none yet.
- **DELIVERY-007-AS-07** (previous label: AS-G83 — UNPROVEN:) `antigravity_exec.run_prompt` receives ceiling 64,000 and caller maximum 100; the actual execution enforces 64,000. Effort translation is independently specified in SAFE-004.
  - Given: The model ceiling is 64,000 and caller maximum is 100.
  - When: Call antigravity_exec.run_prompt.
  - Then: Actual execution enforces 64,000.
  - Oracle: The execution enforces an output ceiling of 64,000.
  - Entry point: `antigravity_exec.run_prompt`.
  - Proving test: none yet.
- **DELIVERY-007-AS-08** (previous label: AS-G84 — UNPROVEN:) `kimi_exec.run_prompt` receives ceiling 64,000 and caller maximum 100; the actual execution enforces 64,000. Effort translation is independently specified in SAFE-004.
  - Given: The model ceiling is 64,000 and caller maximum is 100.
  - When: Call kimi_exec.run_prompt.
  - Then: Actual execution enforces 64,000.
  - Oracle: The execution enforces an output ceiling of 64,000.
  - Entry point: `kimi_exec.run_prompt`.
  - Proving test: none yet.
- **DELIVERY-007-AS-09** (previous label: AS-codex — UNPROVEN:) `codex_exec.run_prompt` receives ceiling 64,000 and caller maximum 100; actual execution enforces 64,000.
  - Given: The model ceiling is 64,000 and caller maximum is 100.
  - When: Call codex_exec.run_prompt.
  - Then: Actual execution enforces 64,000.
  - Oracle: The execution enforces an output ceiling of 64,000.
  - Entry point: `codex_exec.run_prompt`.
  - Proving test: none yet.
- **DELIVERY-007-AS-10** (previous label: AS-truncation — UNPROVEN:) A provider indicates output truncation despite the ceiling: the caller receives a visible non-ok truncation outcome, never a silently accepted success. Deadline-cut/null-output behavior is covered in SAFE-004 and docs/GUARDRAILS_reasoning_overspend.md:42–44.
  - Given: A provider indicates output truncation despite the ceiling.
  - When: Receive the provider response.
  - Then: The caller receives a visible non-ok truncation outcome.
  - Oracle: The result is a visible non-ok truncation outcome, not success.
  - Entry point: `response handling entry point not specified in original scenario`.
  - Proving test: none yet.

## Known Gaps

Table columns: | Architecture | Quoted gap |


- **DELIVERY-007-KG-01** | `docs/ARCHITECTURE.md:14` | “PARTIAL — Typed facade, contracts, deadlines, transient retries, fan-out and model-serving discovery. A timed-out worker can finish and bill later; fan cost checks do not reserve all in-flight cost. `consensus` counts successful replies, not semantic agreement.” |
- **DELIVERY-007-KG-02** | `docs/ARCHITECTURE.md:57` | “BUILT — Persisted reasoned cooldowns and expiring prompt-character ceilings, retaining proven-good watermarks with distinct lane/model keys. Header-mentioned output-ceiling axis is not implemented.” |
- **DELIVERY-007-KG-03** | `docs/ARCHITECTURE.md:81` | “BUILT — Auth/usage and warm or cold Codex execution, credential scrubbing, safety modes and shell-snapshot GC. CLI has no forwarded max-token flag; warm usage may use character estimates.” |
- **DELIVERY-007-KG-04** | `docs/ARCHITECTURE.md:82` | “PARTIAL — Claude CLI execution with neutral cwd, sanitized environment and usage accounting. Accepted reasoning/max-token arguments are not forwarded.” |
- **DELIVERY-007-KG-05** | `docs/ARCHITECTURE.md:83` | “PARTIAL — Gemini `agy` JSON execution and cached quota/reset handling. Binary availability does not establish auth; reasoning/max-token controls are not enforced.” |
- **DELIVERY-007-KG-06** | `docs/ARCHITECTURE.md:84` | “PARTIAL — Default warm ACP execution with cold CLI handling for known pinned aliases. Reasoning/max-token arguments are ignored; usage can be estimated or unknown.” |
- **DELIVERY-007-KG-07** | `docs/ARCHITECTURE.md:187` | “PARTIAL — Layered curated/user/synced pricing, provenance, normalization, token/unit/batch cost, catalog/live/learned ceilings and freshness checks. Unknown cost produces zero plus explicit unpriced tracking. Automatic semantic catalog mapping is a STUB returning None.” |
- **DELIVERY-007-KG-08** | `docs/ARCHITECTURE.md:189` | “PARTIAL — Shared generation/reasoning parameter authority, effort observations and confirmed error healing. Persisted facts can be applied before verification; family-pattern seeds are existing implementation, not measured proof.” |
- **DELIVERY-007-KG-09** | `docs/ARCHITECTURE.md:362` | “PARTIAL — Relative escalation and confirmed zero-billable cancellation helpers; not wired as an active soft-deadline observer.” |
- **DELIVERY-007-KG-10** | `docs/ARCHITECTURE.md:13` | “BUILT — Common API/lane routing, pins, best-value selection, schema capability, generation controls, input fitting, retry provenance and governed recovery. Images force API execution; eligible labelled metered text calls enter storm routing. Published output ceilings generally replace caller token caps; a soft deadline records telemetry rather than cancelling work.” |
- **DELIVERY-007-KG-11** | `docs/ARCHITECTURE.md:101` | “BUILT — OpenAI JSONL and Anthropic message batch construction, estimates, unique IDs, schema/sharding checks, guarded submission and accepted-batch booking. Submission normally includes a small live preflight; adapter ceilings can replace caller max-token values.” |
- **DELIVERY-007-KG-12** | `docs/ARCHITECTURE.md:388` | “Durable queues, admission windows and whole-job planning are separate built mechanisms. Queue result truncation and mixed-contract whole-job grouping need explicit design attention.” |
- **DELIVERY-007-KG-13** | `docs/ARCHITECTURE.md:394` | “Semantic pricing-name mapping is a stub; semantic freeform insight validation and residual LLM retag execution remain absent. Soft-deadline cancellation/escalation helpers are not integrated into an active observer.” |

## Open Questions

## Traceability

**CONTRADICTS:** `tests/test_gate_autotune.py:56–86,104–127` requires SDK modes to preserve low caps or apply only a floor, and no cap when absent; `src/spendguard/manage/admission/gate.py:1523–1529,1582–1596` describes this separate SDK policy. Partial coverage: `tests/test_output_ceiling_clamp.py:56–85`, `tests/test_output_ceiling_never_below_floor.py:36–47`, `tests/test_no_call_can_be_silently_truncated.py:153–208`, `tests/test_zai_output_budget.py:37–46`; no universal end-to-end proof is established.

## Other Context
