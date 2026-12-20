# ACCESS-001: One capability registry and consistent access

## Intent

> “One concept, one home (the canonical-concern registry): a capability is implemented once, not re-derived per caller.” (`INTENT.md:131`, emphasis omitted).

## Decision

- The global standing `CLAUDE.md`, section “Usage-surface capability SSOT”, requires one registry and generated surfaces, with deliberate absences documented; `docs/DOMAIN_TAXONOMY.md:63-68` describes generated driving adapters.
- **Owner decision, 2026-12-11:** A capability may be declared absent from a surface only when it is not possible on that surface; the declaration states why it is not possible.
- **Owner delegated; orchestrator’s choice, 2026-12-11:** Compatibility is promised from 2026-12-11 forward. Ledger history is carried forward and remains readable; an older CLI spelling is retained only when the capability registry declares it as an alias. No other pre-2026-12-11 compatibility is promised.
- Capability implementation has one home and callers use it (`docs/SINGLE_SOURCE_OF_TRUTH.md:9-11, 21-25`). This is distinct from the registry's surface contracts.

## Functional Requirements

- **ACCESS-001-FR-01** (architectural) The complete inventory of capabilities must be declared exactly once in one registry; CLI, API, MCP and HTTP surfaces must be generated from it, with each surface present or marked ABSENT only when impossible on that surface, with a reviewed DELIBERATE declaration explaining why it is impossible. External adapters call published domain surfaces (`docs/DOMAIN_TAXONOMY.md:63-68`). (Global standing `CLAUDE.md`, “Usage-surface capability SSOT”; `docs/DOMAIN_TAXONOMY.md:63-68`.)
- **ACCESS-001-FR-02** (customer) Each shipped surface must make each inventoried capability reachable and discoverable unless it is impossible on that surface and its reviewed deliberate absence explains why. **PROPOSED:** its contract has the same meaning on each declared surface; generated adapters alone do not establish complete equivalence.
- **ACCESS-001-FR-03** (customer, PROPOSED) Equivalent declared calls have consistent parameter meanings, defaults and behavior; this makes the owner’s concern that tests must establish intent rather than mere functioning (Owner decision, 2026-12-11) testable. `docs/GUARDRAILS_reasoning_overspend.md:23-24,74-76` supports dispatch rendering and effort parity, not universal equivalence.
- **ACCESS-001-FR-04** (customer) Generated discoverable documentation states real CLI flags, MCP arguments and API governing kwargs from the registry schema (global standing `CLAUDE.md`, “Usage-surface capability SSOT”). **PROPOSED:** complete behavioral documentation agrees with every applicable surface contract.
- **ACCESS-001-FR-06** (conformance) Registry conformance retains UNREVIEWED entries in the coverage denominator and does not count them as passing; its READINESS.md result is wired to fail-closed selfcheck/CI, and release requires a green gate for the exact commit (global standing `CLAUDE.md`, “Usage-surface capability SSOT”).
- **ACCESS-001-FR-05** (architectural) A capability's underlying concern must have one implementation home used by its callers unless an adjudicated protocol exception applies. (`docs/SINGLE_SOURCE_OF_TRUTH.md:10-22,26-30`.)

- **ACCESS-001-FR-07** (customer) Compatibility is promised from 2026-12-11 forward; carry ledger history forward and keep it readable. Retain an older CLI spelling only if the capability registry declares it as an alias; no other earlier compatibility is promised. (Owner delegated; orchestrator’s choice, 2026-12-11.)

## Acceptance Scenarios

- **ACCESS-001-AS-01**
  - Given: an isolated ledger with two fixture records independently identified A and B, with billed amounts 1 and 2 respectively, and no other records
  - When: CLI and MCP use operation `events` with the fixture ledger path and no date, category or equality filters, and API uses `read_spend_events(path=fixture_path)` with its other arguments None
  - Then: the oracle is exactly (A, 1) and (B, 2) on each; normalize only documented envelope and serialization differences, preserving values and identities.
  - Oracle: the oracle is exactly (A, 1) and (B, 2) on each; normalize only documented envelope and serialization differences, preserving values and identities.
  - Entry point: CLI `spendguard ledger-read`, API `spendguard.ledger_read.read_spend_events`, MCP `spendguard_ledger_read`; FR-02, FR-03
  - Proving test: none yet
  - Core gate: yes
  - Reason: Equivalent ledger reads test that the same capability has the same meaning on each declared surface.
- **ACCESS-001-AS-02**
  - Given: the independently specified API `read_spend_events` signature with optional `since`, `until`, `where`, `category_column`, `limit`, and `path`, each defaulting to None
  - When: its documentation is inspected
  - Then: the oracle is precisely those names, optionality and defaults; CLI help must list positional `operation` and options `--table`, `--event-id`, `--since`, `--since-day`, `--intent-prefix`, `--intent`, `--cap`, `--allow-unsettled`, `--until`, `--path`, `--group-by`, `--conv`, `--deadline-s`, `--json`; MCP must list `operation`, `table`, `group_by`, `event_id`, `since`, `conv`, `deadline_s`, `until`, `path`, `since_day`, `intent_prefix`, `intent`, `cap`, `allow_unsettled`, with all optional at schema level, operation defaulting to `events`, and operation-specific required arguments documented.
  - Oracle: the oracle is precisely those names, optionality and defaults; CLI help must list positional `operation` and options `--table`, `--event-id`, `--since`, `--since-day`, `--intent-prefix`, `--intent`, `--cap`, `--allow-unsettled`, `--until`, `--path`, `--group-by`, `--conv`, `--deadline-s`, `--json`; MCP must list `operation`, `table`, `group_by`, `event_id`, `since`, `conv`, `deadline_s`, `until`, `path`, `since_day`, `intent_prefix`, `intent`, `cap`, `allow_unsettled`, with all optional at schema level, operation defaulting to `events`, and operation-specific required arguments documented.
  - Entry point: CLI `spendguard ledger-read --help`, API reference in `docs/CAPABILITY_REFERENCE.md`, MCP `tools/list`; FR-02, FR-04
  - Proving test: none yet
- **ACCESS-001-AS-03**
  - Given: an isolated registry fixture declaring a tool with required integer `value` and an implementation that increments an isolated counter and returns its input doubled
  - When: listed and called with `value=3`
  - Then: the oracle is a schema requiring integer `value`, result 6 and counter 1.
  - Oracle: the oracle is a schema requiring integer `value`, result 6 and counter 1.
  - Entry point: MCP `tools/list` and `tools/call`; FR-01, FR-02
  - Proving test: none yet
  - Core gate: yes
  - Reason: A registry-declared MCP tool must be discoverable with its contract and invoke its implementation.
- **ACCESS-001-AS-04**
  - Given: the same explicitly global scope and isolated fixture with the sole organization owning all plan usage
  - When: all three doors are called
  - Then: the oracle on each is total $6 = $1 API + $2 subscription (fixture plan) + $3 remote (fixture provider) :: estimated subscription value $4.
  - Oracle: the oracle on each is total $6 = $1 API + $2 subscription (fixture plan) + $3 remote (fixture provider) :: estimated subscription value $4.
  - Entry point: CLI `spendguard receipt`, API `spendguard.receipt.tally`, MCP `capability_receipt__1_receipt_tally`; FR-02, FR-03
  - Proving test: none yet
- **ACCESS-001-AS-05**
  - Given: a fixture registry with one valid MCP tool and a second unregistered tool
  - When: `tests/test_mcp_registration_door.py` runs against each isolated fixture
  - Then: The registered tool is listed once and the injected tool is rejected with a failing outcome. A complete registry-wide provenance proof remains UNPROVEN.
  - Oracle: The registered tool is listed once and the injected tool is rejected with a failing outcome. A complete registry-wide provenance proof remains UNPROVEN.
  - Entry point: structural; FR-01
  - Proving test: none yet
- **ACCESS-001-AS-06**
  - Given: Given a fixture concern registry with one importable implementation home and its caller, then `tests/test_canonical_concerns.py` accepts it; with a non-importable home it fails. Semantic duplicate implementations require a separate whole-repository review and remain UNPROVEN.
  - When: Exercise the action described in the fixture.
  - Then: Given a fixture concern registry with one importable implementation home and its caller, then `tests/test_canonical_concerns.py` accepts it; with a non-importable home it fails. Semantic duplicate implementations require a separate whole-repository review and remain UNPROVEN.
  - Oracle: Given a fixture concern registry with one importable implementation home and its caller, then `tests/test_canonical_concerns.py` accepts it; with a non-importable home it fails. Semantic duplicate implementations require a separate whole-repository review and remain UNPROVEN.
  - Entry point: structural; FR-05
  - Proving test: none yet
- **ACCESS-001-AS-07**
  - Given: Fixture vendor V has model V/alpha returning `alpha-result` and V/beta returning `beta-result`; a fan request returns exactly both model/result pairs, once each, on every applicable surface. UNPROVEN.
  - When: Exercise the action described in the fixture.
  - Then: Fixture vendor V has model V/alpha returning `alpha-result` and V/beta returning `beta-result`; a fan request returns exactly both model/result pairs, once each, on every applicable surface. UNPROVEN.
  - Oracle: Fixture vendor V has model V/alpha returning `alpha-result` and V/beta returning `beta-result`; a fan request returns exactly both model/result pairs, once each, on every applicable surface. UNPROVEN.
  - Entry point: FR-02, FR-03; crossllm API and declared CLI/MCP equivalents
  - Proving test: none yet
- **ACCESS-001-AS-08**
  - Given: A controlled provider returns `red` for image bytes A and `blue` for bytes B. After replacing A with B at the same path, a second request returns `blue`, not cached `red`; UNPROVEN.
  - When: Exercise the action described in the fixture.
  - Then: A controlled provider returns `red` for image bytes A and `blue` for bytes B. After replacing A with B at the same path, a second request returns `blue`, not cached `red`; UNPROVEN.
  - Oracle: A controlled provider returns `red` for image bytes A and `blue` for bytes B. After replacing A with B at the same path, a second request returns `blue`, not cached `red`; UNPROVEN.
  - Entry point: MCP vision
  - Proving test: none yet
- **ACCESS-001-AS-15**
  - Given: Fixture project P has one quarter of plan usage and $1 API; global subscription $8, remote $4, external $0 and estimated value for P $3. Project scope returns $4 = $1 API + $2 subscription + $1 remote :: estimated subscription value $3; global scope returns global components. Missing or stale allocation basis refuses P rather than returning a global amount. UNPROVEN across all surfaces.
  - When: Exercise the action described in the fixture.
  - Then: Fixture project P has one quarter of plan usage and $1 API; global subscription $8, remote $4, external $0 and estimated value for P $3. Project scope returns $4 = $1 API + $2 subscription + $1 remote :: estimated subscription value $3; global scope returns global components. Missing or stale allocation basis refuses P rather than returning a global amount. UNPROVEN across all surfaces.
  - Oracle: Fixture project P has one quarter of plan usage and $1 API; global subscription $8, remote $4, external $0 and estimated value for P $3. Project scope returns $4 = $1 API + $2 subscription + $1 remote :: estimated subscription value $3; global scope returns global components. Missing or stale allocation basis refuses P rather than returning a global amount. UNPROVEN across all surfaces.
  - Entry point: C226
  - Proving test: none yet
- **ACCESS-001-AS-09**
  - Given: A complete fixture inventory contains capabilities A and B. B omitted on HTTP fails conformance; an absence for B passes only if B is impossible on HTTP and its reviewed declaration explains why. A possible B, an unreviewed absence, or a declaration without the reason fails. A generated HTTP adapter for A calls the published domain function once and returns `A-result`. UNPROVEN.
  - When: Exercise the action described in the fixture.
  - Then: A complete fixture inventory contains capabilities A and B. B omitted on HTTP fails conformance; an absence for B passes only if B is impossible on HTTP and its reviewed declaration explains why. A possible B, an unreviewed absence, or a declaration without the reason fails. A generated HTTP adapter for A calls the published domain function once and returns `A-result`. UNPROVEN.
  - Oracle: A complete fixture inventory contains capabilities A and B. B omitted on HTTP fails conformance; an absence for B passes only if B is impossible on HTTP and its reviewed declaration explains why. A possible B, an unreviewed absence, or a declaration without the reason fails. A generated HTTP adapter for A calls the published domain function once and returns `A-result`. UNPROVEN.
  - Entry point: FR-01/02/06
  - Proving test: none yet
- **ACCESS-001-AS-10**
  - Given: Two inventory cells, one passing and one UNREVIEWED, yield denominator 2, passing 1 and a non-green READINESS/selfcheck/CI result; release is blocked. UNPROVEN.
  - When: Exercise the action described in the fixture.
  - Then: Two inventory cells, one passing and one UNREVIEWED, yield denominator 2, passing 1 and a non-green READINESS/selfcheck/CI result; release is blocked. UNPROVEN.
  - Oracle: Two inventory cells, one passing and one UNREVIEWED, yield denominator 2, passing 1 and a non-green READINESS/selfcheck/CI result; release is blocked. UNPROVEN.
  - Entry point: FR-06
  - Proving test: none yet
- **ACCESS-001-AS-11**
  - Given: Green evidence for commit A and a release candidate B with different commit identity block release; green evidence for B permits the conformance gate, subject to other release gates. UNPROVEN.
  - When: Exercise the action described in the fixture.
  - Then: Green evidence for commit A and a release candidate B with different commit identity block release; green evidence for B permits the conformance gate, subject to other release gates. UNPROVEN.
  - Oracle: Green evidence for commit A and a release candidate B with different commit identity block release; green evidence for B permits the conformance gate, subject to other release gates. UNPROVEN.
  - Entry point: FR-06
  - Proving test: none yet
- **ACCESS-001-AS-12**
  - Given: For plain, governed and bulk calls requesting unsupported effort `high`, fixture model supports only `medium`; each dispatches `medium`, emits a warning, records requested `high` and effective `medium`, and estimates `medium`. A supported `medium` request dispatches and records `medium` without translation warning. Output limits are honored or fail loudly (DELIVERY-007). UNPROVEN.
  - When: Exercise the action described in the fixture.
  - Then: For plain, governed and bulk calls requesting unsupported effort `high`, fixture model supports only `medium`; each dispatches `medium`, emits a warning, records requested `high` and effective `medium`, and estimates `medium`. A supported `medium` request dispatches and records `medium` without translation warning. Output limits are honored or fail loudly (DELIVERY-007). UNPROVEN.
  - Oracle: For plain, governed and bulk calls requesting unsupported effort `high`, fixture model supports only `medium`; each dispatches `medium`, emits a warning, records requested `high` and effective `medium`, and estimates `medium`. A supported `medium` request dispatches and records `medium` without translation warning. Output limits are honored or fail loudly (DELIVERY-007). UNPROVEN.
  - Entry point: FR-03, SAFE-004; Owner decision, 2026-12-11
  - Proving test: none yet
- **ACCESS-001-AS-13**
  - Given: With an isolated admission counter and a paid batch requiring staging, invoke equivalent CLI and MCP entries without an approved estimate; each refuses, counter stays 0. With an approved matching estimate each admits once, counter 1. Include compare and each applicable MCP tool; no unsupported assertion that all tools have identical staging. UNPROVEN.
  - When: Exercise the action described in the fixture.
  - Then: With an isolated admission counter and a paid batch requiring staging, invoke equivalent CLI and MCP entries without an approved estimate; each refuses, counter stays 0. With an approved matching estimate each admits once, counter 1. Include compare and each applicable MCP tool; no unsupported assertion that all tools have identical staging. UNPROVEN.
  - Oracle: With an isolated admission counter and a paid batch requiring staging, invoke equivalent CLI and MCP entries without an approved estimate; each refuses, counter stays 0. With an approved matching estimate each admits once, counter 1. Include compare and each applicable MCP tool; no unsupported assertion that all tools have identical staging. UNPROVEN.
  - Entry point: SAFE-003
  - Proving test: none yet
- **ACCESS-001-AS-14**
  - Given: Fixture catalog gives an embedding model a limit of 7 items; submit 8 via `embed_batch` and observe batches of 7 and 1, with no caller-invented limit. `docs/INCIDENTS.md:19-26,35-42` records the recurrence; `tests/test_embed_batch_ceiling.py` is a candidate, not established proof. UNPROVEN.
  - When: Exercise the action described in the fixture.
  - Then: Fixture catalog gives an embedding model a limit of 7 items; submit 8 via `embed_batch` and observe batches of 7 and 1, with no caller-invented limit. `docs/INCIDENTS.md:19-26,35-42` records the recurrence; `tests/test_embed_batch_ceiling.py` is a candidate, not established proof. UNPROVEN.
  - Oracle: Fixture catalog gives an embedding model a limit of 7 items; submit 8 via `embed_batch` and observe batches of 7 and 1, with no caller-invented limit. `docs/INCIDENTS.md:19-26,35-42` records the recurrence; `tests/test_embed_batch_ceiling.py` is a candidate, not established proof. UNPROVEN.
  - Entry point: FR-05; TRUTH-004
  - Proving test: none yet

- **ACCESS-001-AS-16**
  - Given: A pre-2026-12-11 ledger record, one old CLI spelling declared as a registry alias, and another old spelling not declared as an alias.
  - When: Read the carried-forward ledger and invoke both spellings.
  - Then: The historical record remains readable, the declared alias works, and the undeclared spelling has no compatibility promise.
  - Oracle: The record is readable and the declared alias invokes its capability; no compatibility guarantee is asserted for the undeclared spelling.
  - Entry point: CLI and public ledger read surface; FR-07
  - Proving test: none yet

## Known Gaps

- **ACCESS-001-KG-01** `docs/ARCHITECTURE.md:82` subscription_exec **PARTIAL**: “Accepted reasoning/max-token arguments are not forwarded.” — ACCESS-001-AS-12; SAFE-004 and DELIVERY-007 own controls.
- **ACCESS-001-KG-02** `docs/ARCHITECTURE.md:83` antigravity_exec **PARTIAL**: “reasoning/max-token controls are not enforced.” — ACCESS-001-AS-12; SAFE-004 and DELIVERY-007 own controls.
- **ACCESS-001-KG-03** `docs/ARCHITECTURE.md:84` kimi_exec **PARTIAL**: “Reasoning/max-token arguments are ignored” — ACCESS-001-AS-12; SAFE-004 and DELIVERY-007 own controls.
- **ACCESS-001-KG-04** `docs/ARCHITECTURE.md:280` receipt **PARTIAL**: “Project filtering scopes API/value but flat fees, remote and external costs can remain global” and “not complete proportional per-repo allocation.” — ACCESS-001-AS-15; newer `tests/test_receipt_global_dollar_allocation.py:69-114` provides partial regression evidence, not proof the architecture map is current.
- **ACCESS-001-KG-05** `docs/ARCHITECTURE.md:357` mcp_server **PARTIAL**: “Some tools can spend without mandatory budget staging” — ACCESS-001-AS-13; SAFE-003 owns estimate-before-spend.
- **ACCESS-001-KG-06** `docs/ARCHITECTURE.md:369`: “run_jobs plans without its execution budget; delegate supports estimate; bakeoff/vision estimate absent a budget.” — ACCESS-001-AS-13; tool-specific staging and SAFE-003 admission.
- **ACCESS-001-KG-07** `docs/ARCHITECTURE.md:360` compare **PARTIAL**: “Immediate paid comparison command with no separate local estimate stage.” — ACCESS-001-AS-13; SAFE-003 owns the admission contract.
- **ACCESS-001-KG-08** `docs/ARCHITECTURE.md:358`, crossllm **PARTIAL**: “Multiple models from the same vendor can collide in vendor-keyed result maps.” — ACCESS-001-AS-07 — UNPROVEN: both requested models must remain independently identifiable across declared surfaces.
- **ACCESS-001-KG-09** `docs/ARCHITECTURE.md:357`, mcp_server **PARTIAL**: “vision cache keys use path strings rather than image bytes and can become stale after file replacement.” — ACCESS-001-AS-08 — UNPROVEN: a changed image at the same path must not return a stale result.

## Open Questions

None recorded.

## Traceability

Catalog currency checks run as independent isolated scripts for packaged determinism,
signature mutations, and registry mutations, retaining their mutation guards. This
keeps each proof within the runner's existing time budget (Owner 2026-12-15 13:02:
ship working behaviour, simplify iteratively; 15:06: keep code and tests within
time bounds).

`surface-parity` is the mapped promise. `C009` is ledger-read, a concrete cross-surface example, not the identity of the registry itself (`src/spendguard/interface/capability_registry_data.jsonl:9`). C226 declares the receipt entry points in AS-04 (`src/spendguard/interface/capability_registry_data.jsonl:226`); a capability-to-scenario mapping is not a claim of proof.

| Scenario | Capability IDs | End-to-end proving test | Partial evidence | Contradicting tests |
|---|---|---|---|---|
| ACCESS-001-AS-01 | C009 | NONE — UNPROVEN | `tests/test_capability_surface_parity_guard.py:11` checks presence, not equal reads | NONE found in the supplied coverage draft |
| ACCESS-001-AS-02 | Registry-wide; C009 example | NONE — UNPROVEN | `tests/test_capability_documentation_guard.py:12` checks generated reference and API/MCP documentation; `tests/test_capability_surface_parity_guard.py:11` checks presence | NONE found in the supplied coverage draft |
| ACCESS-001-AS-03 | Registry-wide MCP-exposed capabilities | NONE — UNPROVEN | `tests/test_mcp_registration_door.py:142` checks listing, schema and generated handler identity, but does not invoke the new tool end to end | NONE found in the supplied coverage draft |
| ACCESS-001-AS-04 | C226 | NONE — UNPROVEN | `tests/test_receipt_global_dollar_allocation.py:29,42-47,69-85` checks API allocation, separate axes, missing-basis refusal and mocked CLI rendering, including default scope, --all, allocation and refusal (:69-114), not three-surface results | NONE found in the supplied coverage draft |
| ACCESS-001-AS-05 | Registry-wide | NONE — UNPROVEN | `tests/test_mcp_registration_door.py:142-263` checks listing, handler identity and mutations; :288-337 tests injected-tool refusal, not successful valid invocation. | None identified |
| ACCESS-001-AS-06 | Registry-wide | NONE — UNPROVEN | `tests/test_canonical_concerns.py:29-49` checks registry integrity and importable homes, not semantic deduplication. | None identified |

| ACCESS-001-AS-15, AS-07–AS-14 | C226 for AS-15; registry-wide or relevant declared capability for others | NONE — UNPROVEN | AS-15: `tests/test_receipt_global_dollar_allocation.py:69-114` is partial; AS-14: `tests/test_embed_batch_ceiling.py` is a candidate not yet inspected. | NONE established |

Coverage statements are a first pass, not an exhaustive audit of all tests.

## Other Context

### Metadata

**Spec ID:** ACCESS-001  
**Domain:** ACCESS  
**Status:** DRAFT  
**Promise:** `surface-parity` (see `specs/PRODUCT.md`)

### Summary

**Customer promise:** A developer, agent, or account owner can reach and discover the same capability with the same meaning on every shipped surface, or see a reviewed deliberate absence. **Architectural constraint:** one registry, generated bindings and one implementation home deliver that outcome.

### Quick Guidelines

Write intent before implementation. A registered capability identifies its supported surfaces and contract; generated interfaces and documentation must agree with it. Equivalent entry points must deliver equivalent results, not merely exist. An absent end-to-end test is UNPROVEN.

### User Stories

- As a developer running a script, I need the programmatic contract to match the documented capability so I can rely on its parameters and result.
- As an agent delegating work, I need MCP tools to expose the same declared capability and contract as the command line so I can choose an available entry point safely.
- As an account owner reading a receipt, I need the receipt capability to mean the same thing through each declared surface so that its figures are dependable.

### Edge Cases

- A capability may be marked absent only when impossible on that surface, with an explanation; no equivalence claim can be made for an unavailable entry point.
- A declared parameter is required on one surface but optional on another: contract drift must not be mistaken for equivalent behavior (FR-02).
- An interface adapts serialization or argument shape: the equivalence of meaning, not byte identity, is the proposed test (FR-03).
- Legacy registrations do not extend the compatibility promise beyond the stated forward boundary.

### Measurable Outcomes

- All CLI, API, MCP and HTTP adapters derive from the one registry (FR-01).
- Each acceptance scenario has proving evidence; until then it is reported UNPROVEN (PROPOSED).
- Every declared surface contract and generated description agrees with its registry declaration (FR-02, FR-04).

### Key Entities

- **Capability:** A user-facing operation identified by a stable capability ID.
- **Registry:** The source of capability contracts and surface declarations.
- **Surface:** The CLI, programmatic API, MCP or HTTP interface used by a caller.
- **Scenario:** A stable, entry-point-level behavioral claim tested against the user's intent.
