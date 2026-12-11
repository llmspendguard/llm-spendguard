# llm-spendguard client product specifications

INTENT.md is the source of this index. Its 14 load-bearing bullets appear below in their own order, one primary spec per bullet. The six existing domains fit: SAFE (spend authorization), TRUTH (accounting and facts), VALUE (meaning and economics), DELIVERY (work and output), ACCESS (architecture and operations), PRIVACY (sharing). An entry's module status is the architecture's description, not proof of this specification. DRAFT means a file exists; NOT STARTED means no spec file. Related behavior may cross domains without moving its primary owner. There are **14 guarantees, 23 indexed specs (19 DRAFT, 4 NOT STARTED), and KNOWN GAP rows** across the drafts; repeated architecture notes in different specs count once per row. See [README](README.md).

## User journeys

- A developer estimates and governs a job, including its running budget, effort and delivery.
- An account owner discovers spend, reconciles independent provider truth and closes the period.
- An analyst receives proactive advice, measures quality and cost. Experiment-to-promotion is PROPOSED pending acceptance (VALUE-006).
- A team administrator manages allocation, admission policy and sharing authorization.
- An operator installs, diagnoses and recovers the system, including fleet health and verified updates.
- A delegating user monitors subscription headroom and lane readiness and receives the result or an explicit degraded outcome from self-contained delegation.

## Promise and outcome ownership

- **`surface-parity` → ACCESS-001:** every inventoried capability is discoverable on each shipped surface or has a reviewed deliberate absence explaining why it is impossible on that surface; its independently specified scenarios remain UNPROVEN until demonstrated.
- **Work, outcome and quality-at-cost context** (INTENT.md:9-15): VALUE-001 owns attribution (NOT STARTED); VALUE-004 owns measured quality-at-cost routing (NOT STARTED). Explicit work/outcome context requirements and scenarios remain an **UNOWNED GAP**; VALUE-002 is a PROPOSED home, not an accepted decomposition.
- **Proactive ADVISE** (INTENT.md:27-28): VALUE-004 is the proposed home for requirements and measurable advice scenarios; NOT STARTED and UNPROVEN.
- **Cross-cutting reliability** (INTENT.md:30-39): all promise owners must specify and prove reliability on their relevant surfaces; ACCESS-001 covers access and parity, SAFE-002/004 controls, DELIVERY-001/002 delivery, and TRUTH-001/003 accounting. A complete cross-surface reliability contract and evidence remain an **UNOWNED GAP**, not a claim that these specs prove it.

## Load-bearing guarantees in INTENT.md order

| Spec | INTENT.md guarantee (quoted, source line) | Domain | Implementing modules (ARCHITECTURE status) | Spec status |
|---|---|---|---|---|
| [VALUE-003](VALUE-003-agentic-meaning/spec.md) | “Meaning is agentic.” (:93) | VALUE | requirement_judge BUILT; validate, brief, cascade PARTIAL | DRAFT |
| [SAFE-002](SAFE-002-gate-enforcement/spec.md) | “Fail closed.” (:103) | SAFE | gate, runner, weekly_cap_guard, agent_spawn_gate PARTIAL | DRAFT |
| [SAFE-003](SAFE-003-estimate-before-spend/spec.md) | “Estimate before spend” · “never hardcode a price” (:104-105) | SAFE | submit BUILT; bulkgate, gate, pricing, compare PARTIAL | DRAFT |
| [TRUTH-003](TRUTH-003-forensic-call-ledger/spec.md) | “Every call is on the queryable ledger whatever its fate” (:106) | TRUTH | gate, ledger_sync, http_capture, otel_ingest, backfill PARTIAL | DRAFT |
| [DELIVERY-001](DELIVERY-001-class-aware-delivery/spec.md) | “Class-aware delivery.” (:109) | DELIVERY | vendor_call, lane_queue, batch_tracker PARTIAL | DRAFT |
| [DELIVERY-002](DELIVERY-002-rate-admission/spec.md) | “No user sees a 429.” (:112) | DELIVERY | queue_planner, dispatch BUILT; xp_rate_window, lane_queue PARTIAL | DRAFT |
| [SAFE-001](SAFE-001-zero-only/spec.md) | “A $0-only call never pays to RETRY an unsuitable task.” (:115) | SAFE | lane_recovery BUILT; plan_admission, lane_balance PARTIAL | DRAFT; owner decision confirmed |
| [DELIVERY-007](DELIVERY-007-output-budget/spec.md) | “spendguard OWNS the output budget.” (:121) | DELIVERY | adapters BUILT; pricing, subscription_exec, antigravity_exec, kimi_exec PARTIAL | DRAFT |
| [VALUE-005](VALUE-005-whole-evidence/spec.md) | “Never truncate the evidence a judgement reads.” (:124) | VALUE | bulkgate, review, claudecode, chat, conv, workdone, compaction PARTIAL | DRAFT |
| [SAFE-004](SAFE-004-spend-controls/spec.md) | “Every spend control is REAL at the moment it matters, or fails LOUD.” (:126) | SAFE | vendor_call, lane_balance, gate, models, escalation_ladder PARTIAL | DRAFT; owner decision confirmed |
| [TRUTH-004](TRUTH-004-sourced-model-facts/spec.md) | “Model facts are one SOURCED record” (:129) | TRUTH | model_catalog, sync, sync_capabilities BUILT; pricing, models, refresh PARTIAL | DRAFT; owner decision confirmed |
| [ACCESS-001](ACCESS-001-capability-registry/spec.md) | “One concept, one home” (:131) | ACCESS | output_contract, cli BUILT; mcp_server PARTIAL; concern registry not separately status-marked | DRAFT |
| [ACCESS-003](ACCESS-003-unique-names/spec.md) | “Names are unique and semantically true” (:132) | ACCESS | naming/concern registry not separately status-marked | DRAFT |
| [SAFE-005](SAFE-005-deliberate-stop/spec.md) | “A deliberate stop is never downgraded to a fail-open ‘keep going’ or a fake success.” (:133-135) | SAFE | vendor_call, advisor, lane_queue PARTIAL | DRAFT |

## Additional INTENT.md outcomes and boundaries

These are separate only where the numbered guarantee list does not itself cover the outcome. The numbered items are cross-referenced even when covered above.

| Spec | INTENT.md basis | Domain | Modules (ARCHITECTURE status) | Status |
|---|---|---|---|---|
| VALUE-004 | “Actively optimizes where work runs” (:44-53), item 2 | VALUE | best_value, route_utility BUILT; plan_admission, lane_balance PARTIAL | NOT STARTED |
| [TRUTH-001](TRUTH-001-provider-truth/spec.md) | “Reconciles the local ledger to the provider's real bill” (:54-56), item 3 | TRUTH | trust, close BUILT; truth, report, resources PARTIAL | DRAFT |
| VALUE-001 | “Attributes every charge agentically” (:57-58), item 4 | VALUE | classification and attribution modules; see ARCHITECTURE.md | NOT STARTED |
| ACCESS-002 | “Runs warm shared MCP daemons and reports fleet health” (:74-76), item 7 | ACCESS | fleet, release BUILT; mcp_server PARTIAL | NOT STARTED |
| [TRUTH-005](TRUTH-005-cost-axes/spec.md) | “Three cost axes, never one blended total” (:81-83), item 8 (:77-79) | TRUTH | lane_value BUILT; saas PARTIAL | DRAFT |
| [DELIVERY-003](DELIVERY-003-whole-job/spec.md) | “whole-job contract” (:140-141) | DELIVERY | whole_job, lane_queue PARTIAL | DRAFT |
| [VALUE-008](VALUE-008-exact-reuse/spec.md) | “caching” (:137-138) | VALUE | lane_balance, mcp_server PARTIAL | DRAFT; owner decision confirmed |
| SAFE-006 | Server policy may be advisory or enforced; local limits can tighten enforced caps (:147-154) | SAFE | saas PARTIAL | NOT STARTED |
| [PRIVACY-001](PRIVACY-001-sharing/spec.md) | Roll-ups scoped to the connection; unresolved org pushes nothing (:153-154); owner decision adds excerpt consent | PRIVACY | saas, deid PARTIAL | DRAFT |

Items 1, 5 and 6 are covered by SAFE-002/003, TRUTH-003 plus DELIVERY-001/002, and TRUTH-004 respectively. Item 8 and the three axes share TRUTH-005. The client/server cost-computation boundary belongs to TRUTH-001 and TRUTH-005; policy belongs to SAFE-006 and scoped sharing to PRIVACY-001.

## Not in INTENT.md

These earlier entries are NOT STARTED and have no independent INTENT.md basis as written and are retained for owner acceptance or rejection, not counted as derived specs. Some overlap broader INTENT guarantees; the independently asserted details are what remain open.

| Earlier entry | Source or claim to accept or drop |
|---|---|
| VALUE-002 | Work and quality context as a separate spec; INTENT.md:9-15 states the mission but not this separate decomposition. |
| VALUE-006 | Experiment-to-promotion workflow beyond proactive advice (INTENT.md:27-28). |
| VALUE-007 | Dedicated deadline-cut-output spec from `docs/GUARDRAILS_reasoning_overspend.md`; output guarantees now in DELIVERY-007 and SAFE-004. |
| DELIVERY-004 | Separate durable paid-work spec; durable delivery and retries now DELIVERY-001. |
| DELIVERY-005 | Separate honor-or-refuse effort spec; superseded by decision 2 in SAFE-004. |
| DELIVERY-006 | Separate subscription pacing/delegation spec; routing belongs to VALUE-004. |
| SAFE-007, SAFE-008 | Separate reasoning estimate and cumulative-cap specs; their INTENT guarantees belong to SAFE-004. |
| TRUTH-002 | Separate unseen-spend discovery spec; discovery mission belongs with TRUTH-001. |

## Derivation audit

- **Unplaced guarantees:** none among the 14 bullets.
- **Architecture notes bearing on no load-bearing guarantee:** incomplete provider/GPU truth (`docs/ARCHITECTURE.md:301`, :311-315) bears on reconciliation, item 3; opt-in exact/similarity cache with no TTL (:244) bears on caching (:137-138); de-identification limitations (:350) bear on the sharing decision. Fleet broker fallback (:80) also bears on spend-control enforcement, and whole-job provider and mixed-contract limits (:33) also bear on delivery guarantees. The complete disposition of every remaining architecture note has not been established.
- **Earlier draft removals:** the blanket infrastructure-down never-bill claim and corresponding obsolete SAFE-001 scenarios were replaced by decision 1; the honor-or-refuse effort assertion was replaced by decision 2. Duplicated independent index entries were consolidated as listed above; earlier journeys remain.
