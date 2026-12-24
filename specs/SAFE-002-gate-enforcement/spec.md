# SAFE-002 — Gate Enforcement

**Status: DRAFT**

## Intent

> *Fail closed.* `spendguard.require()` raises unless the gate is enforcing; ungoverned LLM code can't run silently.

Source: INTENT.md:103.

## Decision

**Decided under owner delegation, 2026-12-11:** block on a gate error when enforcement was required via `require()`; warn and proceed otherwise. This is not a deliberate spend refusal.

## Functional Requirements

- **SAFE-002-FR-01**: Required enforcement refuses execution if the gate is not enforcing in the actual interpreter. Successful governed calls preserve their provider result.
- **SAFE-002-FR-02**: Block gate errors when `require()` made enforcement mandatory; otherwise warn and proceed.
- **SAFE-002-FR-03**: Batch spend admission must refuse and record an unavailable estimate or cap check, including its exception class and message; an explicit force override must be recorded. Only explicitly identified infrastructure failures outside the cost check may fail open. This applies to batch-purpose uploads and batch creation for both providers. Owner 2026-12-20 15:42: fix all we can; every spend control must be real when it matters or fail loud. Coverage of direct OpenAI batch creation remains unproven.
- **SAFE-002-FR-04**: Realtime pre-call estimation and cap-check failures must refuse with the exception class and message recorded, unless an explicit force override is recorded. Only explicitly identified infrastructure failures outside the cost check may fail open. Accounting after a completed call remains fail-open. Owner 2026-12-20 15:42; Owner 2026-12-15 13:02 and 15:06: ship working behavior within time bounds.
- **SAFE-002-FR-05**: An explicit approved force override on guarded batch submission reaches the bulk gate and is recorded like a `GATE_FORCE` override; absent an override, the bulk gate still refuses. Owner 2026-12-15 12:45, 13:02 and 15:06: retain records, ship working behavior and complete efficiency work within time bounds.
- **SAFE-002-FR-06**: A batch upload with an unsupported or indeterminate endpoint is deliberately refused through the SDK guard, rather than admitted as an ordinary gate error. A legacy row with messages and no URL is estimated as chat before applying its cap. Owner 2026-12-15 13:02 and 15:06: ship working behavior within time bounds.
- **SAFE-002-FR-07**: A typed unknown price is distinct from an estimator failure: admit an uncapped call with a warning naming the surface and model, stating that cost is not captured and how to set a price; refuse if an applicable cap or budget cannot be enforced, unless the explicit allow override is active. A call is capped exactly when its own intent cap, a family or scoped cap covering its intent, or a global daily or monthly budget covers it; a different intent's cap does not cover the call. This applies to token and unit-priced surfaces alike. The default install has no global daily or monthly budget; its per-run realtime and per-batch defaults do not make a call capped for this rule. Do not book an unknown price as zero. Owner 2026-12-14 21:53; Owner 2026-12-15 13:02 and 15:06: ship working behavior within time bounds; Owner 2026-12-20 15:42: estimator errors fail closed.


## Acceptance Scenarios

All scenarios are **UNPROVEN** unless stated. Provider transports are offline spies; expected sends count only provider dispatch.

- **SAFE-002-AS-01** (FR-001): Install both core SDKs, sabotage repair of Anthropic `messages.create` while OpenAI is patched, and call `require()` in that interpreter. Expect a raised enforcement diagnostic naming the missing Anthropic surface and zero transport sends.
  - Given: Install both core SDKs, sabotage repair of Anthropic `messages.create` while OpenAI is patched, and call `require()` in that interpreter.
  - When: Exercise `spendguard.require`.
  - Then: The observed result matches the oracle.
  - Oracle: a raised enforcement diagnostic naming the missing Anthropic surface and zero transport sends.
  - Entry point: `spendguard.require`.
  - Proving test: none yet.
- **SAFE-002-AS-02** (FR-002): After `require()` succeeds, inject a gate callback error before an OpenAI chat transport: expect a surfaced gate-error diagnostic and zero sends. In a separate nonrequired process, expect one warning and exactly one send.
  - Given: After `require()` succeeds, inject a gate callback error before an OpenAI chat transport.
  - When: Exercise `OpenAI chat transport`.
  - Then: The observed result matches the oracle.
  - Oracle: a surfaced gate-error diagnostic and zero sends. In a separate nonrequired process, expect one warning and exactly one send.
  - Entry point: `OpenAI chat transport`.
  - Proving test: none yet.
- **SAFE-002-AS-03** — PROPOSED (FR-002): Propagate an explicit required-mode marker into a child rate-store process and each PreToolUse hook; inject an internal error in each independently. Each emits a named diagnostic and permits zero protected dispatches. The marker transport and lifetime are an open design, not an existing `require()` guarantee.
  - Given: Propagate an explicit required-mode marker into a child rate-store process and each PreToolUse hook; inject an internal error in each independently. Each emits a named diagnostic and permits zero protected dispatches. The marker transport and lifetime are an open design, not an existing `require()` guarantee.
  - When: Exercise `child rate-store process and PreToolUse hooks`.
  - Then: The observed result matches the oracle.
  - Oracle: Propagate an explicit required-mode marker into a child rate-store process and each PreToolUse hook; inject an internal error in each independently. Each emits a named diagnostic and permits zero protected dispatches. The marker transport and lifetime are an open design, not an existing `require()` guarantee.
  - Entry point: `child rate-store process and PreToolUse hooks`.
  - Proving test: none yet.
- **SAFE-002-AS-04** (FR-001): With enforcement disabled in the actual interpreter, `require()` raises a disabled-gate diagnostic and the provider spy sees zero sends.
  - Given: With enforcement disabled in the actual interpreter, `require()` raises a disabled-gate diagnostic and the provider spy sees zero sends.
  - When: Exercise `spendguard.require`.
  - Then: The observed result matches the oracle.
  - Oracle: With enforcement disabled in the actual interpreter, `require()` raises a disabled-gate diagnostic and the provider spy sees zero sends.
  - Entry point: `spendguard.require`.
  - Proving test: none yet.
  - Core gate: yes
  - Reason: Required enforcement must stop a call when the gate is disabled.
- **SAFE-002-AS-05** (FR-001): A correctly installed gate permits one under-cap OpenAI chat call; the returned sentinel payload is unchanged and the spy sees exactly one send.
  - Given: A correctly installed gate permits one under-cap OpenAI chat call; the returned sentinel payload is unchanged and the spy sees exactly one send.
  - When: Exercise `OpenAI chat SDK call`.
  - Then: The observed result matches the oracle.
  - Oracle: A correctly installed gate permits one under-cap OpenAI chat call; the returned sentinel payload is unchanged and the spy sees exactly one send.
  - Entry point: `OpenAI chat SDK call`.
  - Proving test: none yet.
- **SAFE-002-AS-06** (FR-001): For each registered OpenAI and Anthropic sync/async chat, Responses where supported, embeddings and batch creation method, import the SDK after startup, exercise one allowed request and one deliberate refusal; allowed sends once and preserves the result, refused sends zero times. Missing supported SDK imports are explicit failures, not evidence of coverage.
  - Given: For each registered OpenAI and Anthropic sync/async chat, Responses where supported, embeddings and batch creation method, import the SDK after startup, exercise one allowed request and one deliberate refusal; allowed sends once and preserves the result, refused sends zero times. Missing supported SDK imports are explicit failures, not evidence of coverage.
  - When: Exercise `registered OpenAI and Anthropic SDK methods`.
  - Then: The observed result matches the oracle.
  - Oracle: For each registered OpenAI and Anthropic sync/async chat, Responses where supported, embeddings and batch creation method, import the SDK after startup, exercise one allowed request and one deliberate refusal; allowed sends once and preserves the result, refused sends zero times. Missing supported SDK imports are explicit failures, not evidence of coverage.
  - Entry point: `registered OpenAI and Anthropic SDK methods`.
  - Proving test: none yet.
  - Core gate: yes
  - Reason: Every supported governed surface must enforce admission in the calling interpreter.
- **SAFE-002-AS-07** (FR-001): Register an extension method with an admission callback, install and require in the interpreter making the call; deliberate callback refusal produces zero extension transport sends. A separate interpreter without the hook must fail `require()` before sending.
  - Given: Register an extension method with an admission callback, install and require in the interpreter making the call; deliberate callback refusal produces zero extension transport sends. A separate interpreter without the hook must fail `require()` before sending.
  - When: Exercise `registered extension method`.
  - Then: The observed result matches the oracle.
  - Oracle: Register an extension method with an admission callback, install and require in the interpreter making the call; deliberate callback refusal produces zero extension transport sends. A separate interpreter without the hook must fail `require()` before sending.
  - Entry point: `registered extension method`.
  - Proving test: none yet.
- **SAFE-002-AS-08** (FR-001): In a strict-startup child, make gate bootstrap irreparably fail and invoke an SDK call; expect a startup diagnostic and zero transport sends.
  - Given: In a strict-startup child, make gate bootstrap irreparably fail and invoke an SDK call.
  - When: Exercise `SDK call in strict-startup child`.
  - Then: The observed result matches the oracle.
  - Oracle: a startup diagnostic and zero transport sends.
  - Entry point: `SDK call in strict-startup child`.
  - Proving test: none yet.
- **SAFE-002-AS-09** (FR-001): Exercise raw HTTP, `litellm.completion`, Bedrock `invoke_model_with_response_stream`, and Vertex `generate_content` through their real client entry points under required enforcement; for a refused request each provider spy sees zero sends. Capture callbacks alone do not meet this admission oracle.
  - Given: Exercise raw HTTP, `litellm.completion`, Bedrock `invoke_model_with_response_stream`, and Vertex `generate_content` through their real client entry points under required enforcement; for a refused request each provider spy sees zero sends. Capture callbacks alone do not meet this admission oracle.
  - When: Exercise `raw HTTP, litellm.completion, Bedrock invoke_model_with_response_stream, and Vertex generate_content`.
  - Then: The observed result matches the oracle.
  - Oracle: Exercise raw HTTP, `litellm.completion`, Bedrock `invoke_model_with_response_stream`, and Vertex `generate_content` through their real client entry points under required enforcement; for a refused request each provider spy sees zero sends. Capture callbacks alone do not meet this admission oracle.
  - Entry point: `raw HTTP, litellm.completion, Bedrock invoke_model_with_response_stream, and Vertex generate_content`.
  - Proving test: none yet.
- **SAFE-002-AS-10** (FR-001; `refresh`): In the actual pricing-refresh interpreter with a missing gate, expect the enforcement diagnostic and zero provider sends.
  - Given: In the actual pricing-refresh interpreter with a missing gate.
  - When: Exercise `refresh`.
  - Then: The observed result matches the oracle.
  - Oracle: the enforcement diagnostic and zero provider sends.
  - Entry point: `refresh`.
  - Proving test: none yet.
- **SAFE-002-AS-11** — PROPOSED (separate accounting contract; see ledger guarantees): A completed stream with fixture usage 100 input and 20 output tokens and rates $0.01 and $0.02 per token produces one $1.40 priced record; an abandoned stream without usage is explicitly unknown. A fine-tuning completion with provider-reported fixture charge $2 produces one $2 training-cost record.
  - Given: A completed stream with fixture usage 100 input and 20 output tokens and rates $0.01 and $0.02 per token produces one $1.40 priced record; an abandoned stream without usage is explicitly unknown. A fine-tuning completion with provider-reported fixture charge $2 produces one $2 training-cost record.
  - When: Exercise OpenAI chat completions with `stream=True`; fine-tuning job creation via `openai.fine_tuning.jobs.create`, followed by provider-billing reconciliation (completion accounting entry point not established)..
  - Then: The observed result matches the oracle.
  - Oracle: A completed stream with fixture usage 100 input and 20 output tokens and rates $0.01 and $0.02 per token produces one $1.40 priced record; an abandoned stream without usage is explicitly unknown. A fine-tuning completion with provider-reported fixture charge $2 produces one $2 training-cost record.
  - Entry point: OpenAI chat completions with `stream=True`; fine-tuning job creation via `openai.fine_tuning.jobs.create`, followed by provider-billing reconciliation (completion accounting entry point not established)..
  - Proving test: none yet.
- **SAFE-002-AS-12** — PROPOSED (coverage audit, not FR-001): An unread source file causes `audit` to name that file and mark its coverage report incomplete.
  - Given: An unread source file causes `audit` to name that file and mark its coverage report incomplete.
  - When: Exercise `audit`.
  - Then: The observed result matches the oracle.
  - Oracle: An unread source file causes `audit` to name that file and mark its coverage report incomplete.
  - Entry point: `audit`.
  - Proving test: none yet.

`require()` currently attempts repair; the irreparable-fault setup above is essential. `docs/ARCHITECTURE.md:143` says only one patch is checked, but current `gate.py:2525,2543,2578` checks each registered present core surface. No installed SDK still passes vacuously (`gate.py:2539`; `tests/test_require_no_provider.py:41`); optional SDKs have a weaker capture-callback contract (`gate.py:2546,2560`), and capture is not admission. No-SDK and unsupported-surface policy remains open.

## Known Gaps

Table columns: | Architecture | Quoted status and gap |


- **SAFE-002-KG-01** | docs/ARCHITECTURE.md:37 `xp_rate_window` | PARTIAL — SQLite cross-process second/minute request/token reservations and deadlines; oversized requests run alone. Some SQLite infrastructure errors fail open. This is admission accounting, not durable job ownership. |
- **SAFE-002-KG-02** | docs/ARCHITECTURE.md:143 `gate` | PARTIAL — SDK interception for OpenAI/Anthropic realtime, Responses, embeddings, batches and streaming, plus budgets, explicit refusals, external-cost gate and accepted-batch booking. Incidental errors can fail open. `require()` proves at least one patch when SDKs are present, not every surface; no installed SDK passes vacuously. Unknown prices are loudly recorded as unpriced zero, not invented. Abandoned streams and fine-tuning training cost are not fully captured. |
- **SAFE-002-KG-03** | docs/ARCHITECTURE.md:145 `runner` | PARTIAL — Scoped bootstrap directory and child environment for executing commands with startup injection. Bootstrap catches errors; explicit require remains necessary for fail-closed callers. |
- **SAFE-002-KG-04** | docs/ARCHITECTURE.md:147 `weekly_cap_guard` | PARTIAL — PreToolUse protection for recognized raw Codex shell execution and Agent/Task invocations, using cached weekly headroom. Unknown cap blocks absent override; internal errors fail open. |
- **SAFE-002-KG-05** | docs/ARCHITECTURE.md:148 `agent_spawn_gate` | PARTIAL — Whole-task cached agentic near-cap spawn judgment, denial and delegation guidance; visible fail-open on internal failure. |
- **SAFE-002-KG-06** | docs/ARCHITECTURE.md:166 `http_capture` | PARTIAL — Best-effort httpx/requests/urllib response capture with SDK duplicate suppression. **Capture only, no pre-spend enforcement**; streams and some oversized/unknown-length bodies are skipped. |
- **SAFE-002-KG-07** | docs/ARCHITECTURE.md:318 `litellm_adapter` | PARTIAL — Success-callback accounting, skipping already-gated SDK paths; capture only, not pre-spend enforcement. |
- **SAFE-002-KG-08** | docs/ARCHITECTURE.md:319 `bedrock_adapter` | PARTIAL — boto3 response capture; streams are not consumed and unknowns remain unpriced. No admission gate. |
- **SAFE-002-KG-09** | docs/ARCHITECTURE.md:320 `vertex_adapter` | PARTIAL — Sync/async generation and embedding capture; no streaming capture or pre-spend enforcement, with best-effort failure handling. |
- **SAFE-002-KG-10** | docs/ARCHITECTURE.md:193 `refresh` | PARTIAL — Optional paid web-assisted pricing lookup and explicit write mode; rejects truncated lookup replies. Direct SDK use relies on the installed gate rather than a local explicit require. |
- **SAFE-002-KG-11** | docs/ARCHITECTURE.md:256 `audit` | PARTIAL — AST gating/known-model audit and optional estimated whole-file deep chunks. Unread files can yield no findings, so absence alone is not complete coverage proof. |

- **SAFE-002-KG-12** | `docs/ARCHITECTURE.md:51` | “PARTIAL — Measured per-call quota cost, overage avoidance and plan-fraction preflight. Unknown quota can skip checks, so this is not universal fail-closed quota enforcement.” |
- **SAFE-002-KG-13** | `docs/ARCHITECTURE.md:55` | “PARTIAL — Cached quota/overage risk, health/auth/cooldown-aware alternatives and confirmed substitutes. Actual cap refusal does not invent an alternate; unknown auth is not always rejected, and an auth-over-quota setting is unused.” |
- **SAFE-002-KG-14** | `docs/ARCHITECTURE.md:63` | “PARTIAL — Confirmed substitutes, load balancing, prompt adaptations, optional bandit routing and checkpointed bulk delegation. Bulk supports keyed results, schemas, governor capacity, pins, vision API calls, free-lane hedging and batch-on-miss. Caps are checked between chunks; in-flight chunks can overshoot. Empty confined arms widen defaults; estimate deduplicates identical inputs while fresh bulk execution does not. Checkpoint keys omit schema/reasoning/images.” |
- **SAFE-002-KG-15** | `docs/ARCHITECTURE.md:80` | “PARTIAL — Unix-socket broker shares the pool across local clients; connection failure can use a local pool rather than preserving a single host-wide cap.” |
- **SAFE-002-KG-16** | `docs/ARCHITECTURE.md:105` | “PARTIAL — Fresh estimate/test/eval evidence tied to contract and data signatures, realtime checks, latency/output learning and runaway checks. Default mode warns rather than blocks. Evaluation clips evidence to its first 12,000 characters with notice, so is not whole-evidence judging.” |
- **SAFE-002-KG-17** | `docs/ARCHITECTURE.md:136` | Non-cost registered callbacks retain a fail-open boundary; cost-estimate callbacks must opt in to fail-closed handling. Installation remains best effort per surface, so registration alone does not establish comprehensive SDK coverage. Direct OpenAI batch creation remains a coverage gap. |
- **SAFE-002-KG-18** | `docs/ARCHITECTURE.md:144` | “BUILT — Managed repo rules, venv/user startup hooks, interpreter coverage, skill installation and schema-driven setup. Startup bootstrap catches installation failure, making explicit `require()` important. Skill installation copies instructions rather than all supporting assets.” |
- **SAFE-002-KG-19** | `docs/ARCHITECTURE.md:357` | “PARTIAL — Stdio JSON-RPC and threaded HTTP MCP, client registration and 23 tools. Some tools can spend without mandatory budget staging; vision cache keys use path strings rather than image bytes and can become stale after file replacement.” |
- **SAFE-002-KG-20** | `docs/ARCHITECTURE.md:359` | “BUILT — HTTP ask/embed/metadata/health surface with body limits, refusal responses and token requirement off loopback. `serve` requires enforcement; constructing a server alone does not.” |
- **SAFE-002-KG-21** | `docs/ARCHITECTURE.md:363` | “BUILT — Lazy package API, optional adapter installers and automatic gate bootstrap; bootstrap can fail open unless required mode is set. Cost function is exported as estimate_cost to avoid shadowing estimate module.” |
- **SAFE-002-KG-22** | `docs/ARCHITECTURE.md:391` | “Gate enforcement is not universal fail-closed coverage. Raw HTTP, LiteLLM, Bedrock and Vertex capture must not be mistaken for pre-spend admission; abandoned streams and fine-tuning cost have gaps.” |

## Open Questions

## Traceability

Partial evidence: `tests/test_lazy_sdk_enforcement.py:39–88,260–270` checks selected registered surfaces, unchanged results, ledger and zero transport on refusal; `tests/test_gate_failclosed.py:56,76` covers disabled and budget states. `tests/test_deliberate_refusal_is_never_failopen.py:54,77`, `tests/test_agent_spawn_gate.py:113`, and `tests/test_runner_wrapper.py:78` permit incidental errors without establishing required mode. None proves the proposed cross-process strict policy.

## Other Context

### Located cross-check findings

- FR-002: the error policy is decided; cross-process marker transport remains proposed in AS-003.
- KNOWN GAP line 143: stale core-patch description and vacuous/optional SDK distinctions; see AS-012 note.
- AS-001 and old G143: repairable fault and coupled accounting oracles; see AS-001/011.
- Coverage: normal, disabled, startup, import, SDK and fine-tuning paths omitted; see AS-004–011.
- KNOWN GAP: quota, admission, startup, extension and MCP boundaries omitted; see cited rows.
- Traceability: selected positive and nonrequired fail-open tests omitted; see Traceability.
- Cross-spec mappings: accounting and auditing are separately labelled, and SAFE-003/004 reference the decided policy.


### Deployment and interpreter ownership

Distribution keeps the green pointer as its target and declares any known difference from the running source, including the promotion command. Cached wheels require commit and content provenance; unproved wheels cannot establish convergence, and rollback requires a uniquely proven cached wheel. A supervised consumer may skip restart only with proof of the target process identity and an installation predating its start; unknown state remains eligible for restart. The pre-push interpreter must satisfy its declared requirements before reuse or fingerprinting. These checks follow the 2026-12-15 13:02 and 15:06 rules for working behaviour and time efficiency; the 12:45 rule permits pruning rebuildable caches.

A venv may contain `.spendguard-version-pin`, an atomic, single-version PEP 440 marker beside its hook-free marker. It moves with the venv and does not depend on fleet registry state. Setting the marker validates the venv and version and installs nothing; show and clear expose its state, including an already absent marker. A malformed marker is a named problem and can be cleared. A gated run continues enforcing and can re-register its venv without removing the marker.

Distribution, including check and dry-run, reports the pin and installed version without changing the package or hook. A matching, enforcing pin is healthy; a mismatch, missing package, malformed marker or failed enforcement is a named unhealthy result and is not repaired automatically. Fleet stale output identifies pinned consumers and both versions. Explicit hook installation may refresh the hook against the installed package but must not replace that package; hook removal from a pinned venv is refused. Package refresh, editable-install self-heal, release convergence and fleet update must skip or name a refusal for pinned or malformed targets. Auto-install and command bootstrap install the in-process gate without replacing the venv package. Remote startup checks the marker before package or hook installation and refuses installation if the check cannot be made.

Release convergence and consumer reports compare each venv with its valid pin, or with the release if unpinned. A matching pin counts as converged and is identified as pinned; a mismatched or invalid pin is a named failure, without upgrade advice. Hook installation verifies the retained package version against the pin before writing hooks. When preferring an unpinned installed package it reports that version and refuses a conflicting explicitly requested version. This follows the 2026-12-15 13:02 rule to ship working behaviour and simplify iteratively, and 15:06 on time and space efficiency.

The 2026-12-15 12:45 rule retains records compactly, drops unfinished work older than 24 hours while keeping its record, and permits pruning rebuildable caches; 13:02 requires working behaviour and iterative simplification; 15:06 requires time and space efficiency. The pin needs no registry migration or new store, and distribution reads the small marker per venv; maintenance and live-data migration remain off host request paths.

Overlapping convergences for distinct user sites sharing a quarantine root serialize staging publication with audit preflight. Legacy-root marker validation and adoption share that lock, so concurrent creation inside the configured home converges on one authenticated marker. An unmarked existing root outside that home remains a refusal. A live staging directory cannot be mistaken for a missing audit; an abandoned staging directory without an audit remains a refusal.

Owner 2026-12-15 12:45, 13:02 and 15:06: resolving a restore conflict with keep-live preserves the live state even when the counterpart is absent, records the choice and applies the usual quarantine cleanup. Restore-quarantined retains its existing behavior. Conflict listing emits one JSON array, with each textual diff in its conflict's `diff` field.

Interpreter distribution probes use a configurable finite production timeout and report a distinct `probe timed out` cause on expiry. Their read-only regression does not race a wall-clock deadline. The default accommodates measured CPU contention, consistent with owner 2026-12-15 13:02 (ship working behaviour, simplify iteratively) and 15:06 (time and space efficiency).

Distribution dependency proofs reuse each offline release wheel for matching fixture manifests while giving each case its own wheelhouse and consumer environments. Shared-site proofs install the editable release only into the site that survives the fixture's site-sharing setup. These retain the end-to-end refusal checks under owner 2026-12-15 13:02 and 15:06's working-behavior and time-bound requirements.

Owner 2026-12-15 12:45, 13:02 and 15:06: ship correct behavior within time bounds while retaining records and keeping maintenance off request paths. Default HEAD deployment must refuse a stale or unverifiable upstream rather than promote an older release. An editable install and its RECORD verification must select the same writable site scheme. A venv declaring itself hook-free must be reported as declared, never armed, and any spendguard-owned startup hook already present must be removed without removing another owner's hook.

Owner 2026-12-16: distribution targets must reflect interpreter ownership. Declared test venv roles are hook-free even before their marker exists; the configured main-checkout dev venv is the sole dev target. Temporary and scratchpad interpreters and interpreters in spendguard's own development worktrees are skipped without removing existing hooks; interpreters in another repository's worktrees are ordinary consumer targets. Every existing skipped interpreter is probed after the run; an unavailable probe is UNREVIEWED and never healthy, while already unarmed skipped interpreters are listed separately. Enforcing interpreters may self-register regardless of location; the registry retirement sweep removes dead entries. Equivalent user sites are one target. Versioned service environments are selected from the service's current declaration. Distribution reports each target's classification and names refusals affecting consumer arming. These rules do not infer whether an interpreter uses an LLM. This preserves the owner 2026-12-15 12:45, 13:02 and 15:06 requirements for retained records, correct behavior and bounded request work.

Service reference proof follows declared executable paths through symlinks, wrapper exec lines, and service environment variables. A reference that cannot be resolved is reported as a named refusal for that interpreter; it does not prevent the workspace auto-arm pass from converging unrelated interpreters. This follows Owner 2026-12-15 13:02 and 15:06: ship correct behavior within time bounds.

Service selection considers each declaration's program, arguments, working directory and environment alongside its own launchd state. An unrelated unsupported executable does not refuse another service's environment. An explicitly referenced but unloaded environment is reported as not loaded and remains eligible for distribution; a scheduler failure remains unknown. Inherited launchd labels prove supervision only when launchd identifies the registering process itself. These rules follow Owner 2026-12-15 13:02 and 15:06 on correct behavior within time bounds.

External interpreter distribution resolves the selected wheel's required dependency metadata for the target interpreter and stages compatible cached wheels in its private runtime, without installing packages into the interpreter's host sites. Offline cache misses must identify the missing requirement. Before arming, an isolated import probe must prove the selected runtime and applicable dependencies load from that runtime; the startup hook gives it precedence over host packages.

Interpreters sharing a user site each require their own dependency preflight; a failure holds the shared target, and a successful target is mutated once. An editable install with the target version is not a converged wheel consumer and must undergo preflight and conversion. This follows Owner 2026-12-15 13:02 and 15:06: ship correct behavior within time bounds.

The selected interpreter's configured probe deadline also applies to startup and SDK gate-state verification, so load does not silently replace that budget with a shorter default (Owner 2026-12-15 13:02 and 15:06).

Installed runtime RECORD verification checks package-file hashes and coverage while allowing installer-owned `INSTALLER`, `REQUESTED`, `direct_url.json`, `RECORD`, and bytecode under `__pycache__` to be rewritten or recorded without hashes. Wheel payload authentication remains strict. This follows the [installed project recording specification](https://packaging.python.org/en/latest/specifications/recording-installed-packages/) and [pip wheel installation](https://github.com/pypa/pip/blob/main/src/pip/_internal/operations/install/wheel.py), consistent with Owner 2026-12-15 13:02 and 15:06.

Distribution packaging proofs materialize only Git-tracked working-tree files in a private checkout, preserving edits while excluding untracked artifacts; tests must not copy the repository root. Owner 2026-12-15 13:02: ship working behaviour, simplify iteratively; 15:06: keep code and tests within time bounds.
