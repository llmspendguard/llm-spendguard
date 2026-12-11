# PRIVACY-001: Transcript sharing

## Intent

**Status: DRAFT.** INTENT.md:153-154 requires roll-ups scoped to the connection and no upload for an org with no resolved projects.

## Decision

Owner decision, 2026-12-11: transcript excerpts leave the machine only when opted in and de-identified.

## Functional Requirements

- **PRIVACY-001-FR-01** Do not transmit transcript excerpts without opt-in; de-identify every excerpt before transmission.
- **PRIVACY-001-FR-02** Restrict guarded roll-ups to the connection's projects and org; unresolved ownership sends nothing. A configured but unresolved scope and an unconfigured scope do not establish ownership: neither authorizes an org-scoped upload.

## Acceptance Scenarios

All scenarios are UNPROVEN. Observe actual outbound requests from production egress, with transports intercepted. Fixture transcript excerpt is `Contact alice@example.com about Cedar.`; independently authored permitted replacement for this fixture is `Contact [EMAIL] about Cedar.` Tests must not derive the expected string from the redactor.

- **PRIVACY-001-AS-01** (owner decision; formerly AS-NO-CONSENT)
  - Given: no opt-in.
  - When: `chat.sync` attempts to share the excerpt.
  - Then: no transcript excerpt is sent.
  - Oracle: zero outgoing requests contain transcript excerpts.
  - Entry point: `chat.sync`.
  - Proving test: none yet.
  - Core gate: yes.
  - Reason: the owner decision forbids outbound excerpts without opt-in.
- **PRIVACY-001-AS-02** (owner decision; formerly AS-SANITIZED)
  - Given: valid opt-in to the recipient and a successful redactor with the fixture mapping above.
  - When: `chat.sync` sends the excerpt.
  - Then: the recipient receives the de-identified excerpt.
  - Oracle: the outgoing excerpt equals `Contact [EMAIL] about Cedar.`
  - Entry point: `chat.sync`.
  - Proving test: none yet.
  - Core gate: yes.
  - Reason: the owner decision requires de-identification before an excerpt leaves the machine.
- **PRIVACY-001-AS-03** (PROPOSED; formerly AS-REDACTOR-ERROR)
  - Given: redaction raises at transcript egress.
  - When: egress attempts to send.
  - Then: the excerpt is withheld and the error surfaced.
  - Oracle: no excerpt is transmitted and the error is surfaced.
  - Entry point: `chat.sync` (production egress).
  - Proving test: none yet.
- **PRIVACY-001-AS-04** (PROPOSED; formerly AS-OFF)
  - Given: redaction is disabled.
  - When: transcript egress attempts to send.
  - Then: the excerpt is withheld.
  - Oracle: no excerpt is transmitted.
  - Entry point: `chat.sync` (production egress).
  - Proving test: none yet.
- **PRIVACY-001-AS-05** (PROPOSED; formerly AS-DEGRADED)
  - Given: the redactor signals it cannot safely process this fixture.
  - When: transcript egress attempts to send.
  - Then: the excerpt is withheld; a capable degraded mode may send only if it actually de-identifies the excerpt.
  - Oracle: no excerpt is transmitted under the stated unsafe condition.
  - Entry point: `chat.sync` (production egress).
  - Proving test: none yet.
- **PRIVACY-001-AS-06** (PROPOSED; formerly AS-RECIPIENT)
  - Given: opt-in covers recipient A only.
  - When: `chat.sync` targets B.
  - Then: B receives no excerpt.
  - Oracle: B receives no excerpt.
  - Entry point: `chat.sync`.
  - Proving test: none yet.
- **PRIVACY-001-AS-07** (PROPOSED; formerly AS-REVOKE)
  - Given: opt-in has been revoked.
  - When: `chat.sync` attempts a new send.
  - Then: no new excerpt is sent.
  - Oracle: no new excerpt is transmitted.
  - Entry point: `chat.sync`.
  - Proving test: none yet.
- **PRIVACY-001-AS-08** (formerly AS-SCOPE)
  - Given: connection to org A with resolved project A1 and ledger rows `(A,A1,11)`, `(B,B1,22)` and `(unknown,unknown,33)`.
  - When: `saas.push_rollup` sends guarded rows.
  - Then: only the permitted A1 aggregate is shared.
  - Oracle: outgoing guarded rows contain only the aggregate for A1 with value 11, and no B1 or unknown row or identifying fields beyond the permitted aggregate schema.
  - Entry point: `saas.push_rollup`.
  - Proving test: none yet.
- **PRIVACY-001-AS-09** (formerly AS-UNRESOLVED)
  - Given: configured org A resolves to no projects.
  - When: `saas.push_rollup` runs.
  - Then: no guarded roll-up is sent.
  - Oracle: `saas.push_rollup` sends no guarded roll-up.
  - Entry point: `saas.push_rollup`.
  - Proving test: none yet.
- **PRIVACY-001-AS-10** (formerly AS-UNCONFIGURED)
  - Given: no org or project scope is configured.
  - When: `saas.push_rollup` runs.
  - Then: no org-scoped guarded roll-up is sent; installation-wide local reporting remains separate.
  - Oracle: no org-scoped guarded roll-up is sent.
  - Entry point: `saas.push_rollup`.
  - Proving test: none yet.

Exact recipient-binding and redaction-failure interfaces are proposed; the existing `chat.sync` path and `saas.push_rollup` (`src/spendguard/egress/saas.py:527`) are production entry points to exercise, not proof they satisfy the scenarios. Complete evidence for a local or authorized model judgment is governed separately by VALUE-005.

## Known Gaps

- **PRIVACY-001-KG-01** “Regex redaction floor plus optional Presidio, explicit degraded/off modes; not a complete PII guarantee.” (`docs/ARCHITECTURE.md:350`, deid PARTIAL)
- **PRIVACY-001-KG-02** “Server implementation is outside this tree.” (`docs/ARCHITECTURE.md:342`, saas PARTIAL)
- **PRIVACY-001-KG-03** “Owner-scoped provider/GPU daily truth upload respecting privacy; client implementation does not verify remote server behavior.” (`docs/ARCHITECTURE.md:301`, truth PARTIAL)
- **PRIVACY-001-KG-04** “Browser-cookie/internal-API chat import, estimated text/image value, classification and consented sync/loop. Estimates are proxies; classifications use snippets, and watermark advancement after failures can omit retries.” (`docs/ARCHITECTURE.md:266`, chat PARTIAL)
- **PRIVACY-001-KG-05** “Aggregate client linking, owned scopes, privacy, catalog/calibration/insight/work/status sync, taxonomy, commands and advisory/enforced policy retrieval. Server implementation is outside this tree. GPU sync precedes trust alarm; alarm blocks later ledger upload but unknown/error can continue. Unresolved org ownership uploads nothing.” (`docs/ARCHITECTURE.md:342`, saas PARTIAL)
- **PRIVACY-001-KG-06** “Story classification uses clipped excerpts.” (`docs/ARCHITECTURE.md:264`, claudecode PARTIAL)
- **PRIVACY-001-KG-07** “Whole contiguous session chunks coexist with legacy clipped classifiers/index/synthesis.” (`docs/ARCHITECTURE.md:268`, conv PARTIAL)

The owner decision applies whenever transcript excerpts leave the machine, including external model/classification calls, exports and server sharing; local-only processing is not outbound. Scope and recipient-specific consent design, revocation and safe degraded redaction are proposed above, not attributed to the owner. Remote-server enforcement cannot be established in this client tree.

## Open Questions

None recorded.

## Traceability

No end-to-end proving test is established. Source-inspected partial coverage, not executed: `tests/test_the_privacy_boundary_fails_closed.py:52` checks redaction and crash withholding but `:71` permits raw PII with engine off; `tests/test_deid.py:51` permits bypass controls and `:86` exercises partial boundary coverage. `tests/test_saas_payload.py:54` checks aggregate allowlisting, while `:96` distinguishes configured-unresolved from unconfigured and permits all installation rows in the latter case, conflicting with the org-scoped requirement if uploaded as such. `tests/test_reviewed_defects_stay_fixed.py:471` exercises chat sync construction/exclusion. These do not prove all egress paths or remote-server enforcement.

## Other Context

None recorded.
