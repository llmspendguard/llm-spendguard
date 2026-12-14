# TRUTH-005: Separate cost axes and unknown legacy evidence

## Intent

**Status: DRAFT.** INTENT.md:81-83: “Real dollars are named components — API (per-token) + Subscription (flat plan fee) + Remote (compute). Estimated subscription value is separate after `::`. Guarded savings (measured + counterfactual) is a third, separate axis. None of the three is summed with another.”

## Decision

Owner decision, 2026-12-11: legacy rows over the ceiling without cache evidence are unknown, with the gap named.

## Functional Requirements

- **TRUTH-005-FR-01** Show actual API, subscription and remote components as real dollars, estimated subscription value separately, and guarded savings separately; never add the axes together.
- **TRUTH-005-FR-02** Report legacy rows over the ceiling without cache evidence as unknown and name the missing evidence.

- **TRUTH-005-FR-03** Distinguish measured savings from counterfactual savings and avoided-overage dollars from quota-preserved value (INTENT.md § What it does).
- **TRUTH-005-FR-04** Preserve client-computed `spend_micros` on the server without repricing and scope rollups to the connection's projects/org (INTENT.md § Boundary with the server).
- **TRUTH-005-FR-05** **PROPOSED allocation policy:** for a project and reporting period, allocate observed shared subscription, remote and external costs using that project's measured plan usage divided by total measured plan usage for the same period. Label assumed fees as assumed; refuse a numerical allocation when the basis is missing or stale. This denominator and its application to all shared components are design choices, not an owner decision.

## Acceptance Scenarios

Each fixture has independently supplied numbers; all scenarios are **UNPROVEN**.

- **TRUTH-005-AS-09** Given gate-recorded API spend and a positive provider reconciliation, when the receipt tally is read, the gate-recorded component equals the unchanged API amount for each window and the signed components sum to a separately labelled combined figure and the receipt names the addition without mixing estimated subscription value into billed dollars. Proving test: `tests/test_reconciled_provider_receipt.py::positive_provider_reconciliation`.
- **TRUTH-005-AS-10** Given a negative provider reconciliation, when the receipt is rendered, over-attribution is shown separately as a subtraction and the components equal the separate combined figure while the API amount remains gate-recorded. Proving test: `tests/test_reconciled_provider_receipt.py::negative_provider_reconciliation`.
- **TRUTH-005-AS-11** Given reconciliation for multiple projects and an unattributed reconciliation, project and conversation provenance include only their own reconciliation rows; only all-repositories provenance includes and names unattributed reconciliation. Proving test: `tests/test_reconciled_provider_receipt.py::scoped_provider_reconciliation`.
- **TRUTH-005-AS-12** Given gate-recorded spend alone, receipt rendering is unchanged by the provenance data. Proving test: `tests/test_reconciled_provider_receipt.py::gate_only_receipt_unchanged`.

- **TRUTH-005-AS-01**
  - Given: For period P, project A has 25 measured usage units of 100 total, API cost 10, observed subscription fee 40, remote 20 and external 8. The allocation policy is PROPOSED.
  - When: Run `spendguard receipt` for project A.
  - Then: Project components are API 10, subscription 10, remote 5 and external 2, with allocation basis 25/100 and period P named.
  - Oracle: API 10, subscription 10, remote 5, external 2; basis 25/100 and period P named.
  - Entry point: `spendguard receipt`
  - Proving test: none yet
- **TRUTH-005-AS-02**
  - Given: The same shared fees as AS-001, but an absent usage denominator; the allocation policy is PROPOSED.
  - When: Run `spendguard receipt` for the project.
  - Then: Allocated subscription, remote and external amounts are UNKNOWN, with missing basis named.
  - Oracle: UNKNOWN for each allocated shared amount, with missing basis named.
  - Entry point: `spendguard receipt`
  - Proving test: none yet
- **TRUTH-005-AS-07**
  - Status: PROPOSED allocation.
  - Given: an expired usage basis for period P
  - When: Run the scenario through its specified entry point.
  - Then: expected allocated shared amounts UNKNOWN with stale basis named.
  - Oracle: expected allocated shared amounts UNKNOWN with stale basis named.
  - Entry point: `spendguard receipt`
  - Proving test: none yet
- **TRUTH-005-AS-08**
  - Given: a subscription fee of 40 supplied as an assumption rather than observed
  - When: Run the scenario through its specified entry point.
  - Then: expected subscription fee 40 labelled assumed.
  - Oracle: expected subscription fee 40 labelled assumed.
  - Entry point: `spendguard receipt`
  - Proving test: none yet
- **TRUTH-005-AS-03**
  - Given: API 10, observed subscription 20 and remote 30, subscription estimated value 80 and measured savings 5 plus counterfactual savings 7
  - When: Run the scenario through its specified entry point.
  - Then: expected real total 60 = 10 + 20 + 30, `::` estimated subscription value 80, and separate savings 5 measured / 7 counterfactual; no cross-axis total.
  - Oracle: expected real total 60 = 10 + 20 + 30, `::` estimated subscription value 80, and separate savings 5 measured / 7 counterfactual; no cross-axis total.
  - Entry point: `spendguard receipt`
  - Proving test: none yet
  - Core gate: yes
  - Reason: Real costs, estimated value and savings must remain separate.
- **TRUTH-005-AS-04**
  - Given: legacy row L with independently supplied token ceiling 100, reported tokens 120 and no cache evidence
  - When: Run the scenario through its specified entry point.
  - Then: expected L UNKNOWN and missing cache evidence named, not zero or a presumed cache hit.
  - Oracle: expected L UNKNOWN and missing cache evidence named, not zero or a presumed cache hit.
  - Entry point: `spendguard cost-integrity`
  - Proving test: none yet
  - Core gate: yes
  - Reason: Unsupported legacy cost evidence must remain unknown.
- **TRUTH-005-AS-05**
  - Given: a fixture with measured avoided overage 4 and quota-preserved value 9
  - When: Run the scenario through its specified entry point.
  - Then: expected those separate values with their measurement/counterfactual bases, not 13 billed dollars.
  - Oracle: expected those separate values with their measurement/counterfactual bases, not 13 billed dollars.
  - Entry point: Not established by this scenario.
  - Proving test: none yet
- **TRUTH-005-AS-06**
  - Given: project A in org X attests `spend_micros=1250000`, server price would produce 2000000, and project B lies outside the connection
  - When: Run the scenario through its specified entry point.
  - Then: expected independent server read 1250000 for A/X and no B upload.
  - Oracle: expected independent server read 1250000 for A/X and no B upload.
  - Entry point: `spendguard saas crosscheck`
  - Proving test: none yet
## Known Gaps

Receipt visibility acceptance: every fixed section reports its content or names its unavailable,
stale, or truncated state and the omitted count (or count unknown); one failed reader does not
hide other sections and an incomplete receipt exits nonzero. Capped lists state exact omissions.
Cached leak, residency and batch completeness evidence states its age when stale. Queue drain
advice applies only to runnable work, with separate diagnostics for failed and gate-blocked rows.
These requirements add no reads and keep actual dollars separate from estimated plan value.

- **TRUTH-005-KG-01** “Project filtering scopes API/value but flat fees, remote and external costs can remain global; default CLI is a global table plus value tree, not complete proportional per-repo allocation.” — `docs/ARCHITECTURE.md:280`, receipt PARTIAL
- **TRUTH-005-KG-02** “Exact historical context attribution, complete project-proportional receipt allocation, provider truth for every category and independently verified server behavior are not established by this tree.” — `docs/ARCHITECTURE.md:395`
- **TRUTH-005-KG-03** `docs/ARCHITECTURE.md:162` — “BUILT — Canonical v6 event ledger, decimal-text money, separate cost axes, UTC event timestamps and configured reporting timezone, repaired indexes, deduplication, adjustments/reversals, period locks and hash-chained audit. Compatibility totals can include multiple axes; bulk retag uses summary audit rather than per-row lock checks.” — TRUTH-005-AS-01–006; amount provenance, unknown evidence and external verification — UNPROVEN
- **TRUTH-005-KG-04** `docs/ARCHITECTURE.md:165` — “PARTIAL — Capture completeness, batch true-down and realtime reconstruction/sync. Realtime evidence is cached/forensic with representative project attribution, not comprehensive provider billing truth. Some fetch failures lack full completeness flags; correction clearing can precede failed-provider skips.” — TRUTH-005-AS-01–006; amount provenance, unknown evidence and external verification — UNPROVEN
- **TRUTH-005-KG-05** `docs/ARCHITECTURE.md:170` — “PARTIAL — Stable trace/span deduplicated exported-cost or priced-token ingestion. Cache token metadata affects price but is not fully forwarded; candidate counts can include deduplicated rows.” — TRUTH-005-AS-01–006; amount provenance, unknown evidence and external verification — UNPROVEN
- **TRUTH-005-KG-06** `docs/ARCHITECTURE.md:171` — “PARTIAL — FOCUS-shaped CSV/JSON and reconciliation export. Subscription-covered rows lack numeric EffectiveCost/allocated flat plan fee.” — TRUTH-005-AS-01–006; amount provenance, unknown evidence and external verification — UNPROVEN
- **TRUTH-005-KG-07** `docs/ARCHITECTURE.md:187` — “PARTIAL — Layered curated/user/synced pricing, provenance, normalization, token/unit/batch cost, catalog/live/learned ceilings and freshness checks. Unknown cost produces zero plus explicit unpriced tracking. Automatic semantic catalog mapping is a STUB returning None.” — TRUTH-005-AS-01–006; amount provenance, unknown evidence and external verification — UNPROVEN
- **TRUTH-005-KG-08** `docs/ARCHITECTURE.md:264` — “PARTIAL — Incremental transcript usage, classification, invoice/overage ingestion, window attribution and context trajectories. Covered chat has billed zero and separate estimated value; inferred overage is provisional until invoices replace it. Story classification uses clipped excerpts.” — TRUTH-005-AS-01–006; amount provenance, unknown evidence and external verification — UNPROVEN
- **TRUTH-005-KG-09** `docs/ARCHITECTURE.md:265` — “PARTIAL — Codex usage import, project classification, daily value and sync; final session model can misprice mixed-model usage.” — TRUTH-005-AS-01–006; amount provenance, unknown evidence and external verification — UNPROVEN
- **TRUTH-005-KG-10** `docs/ARCHITECTURE.md:266` — “PARTIAL — Browser-cookie/internal-API chat import, estimated text/image value, classification and consented sync/loop. Estimates are proxies; classifications use snippets, and watermark advancement after failures can omit retries.” — TRUTH-005-AS-01–006; amount provenance, unknown evidence and external verification — UNPROVEN
- **TRUTH-005-KG-11** `docs/ARCHITECTURE.md:268` — “PARTIAL — Canonical org/team/project resolution, human precedence, batch links, session chunks, segments and realtime/GPU attribution. Whole contiguous session chunks coexist with legacy clipped classifiers/index/synthesis. Segmentation uses every user record rather than an ask classifier; realtime tallies are explicit lower bounds.” — TRUTH-005-AS-01–006; amount provenance, unknown evidence and external verification — UNPROVEN
- **TRUTH-005-KG-12** `docs/ARCHITECTURE.md:296` — “PARTIAL — Source protocol and unified truth/captured/residual report, with unknown/completeness explicit; not every cost category has a truth adapter.” — TRUTH-005-AS-01–006; amount provenance, unknown evidence and external verification — UNPROVEN
- **TRUTH-005-KG-13** `docs/ARCHITECTURE.md:301` — “PARTIAL — Owner-scoped provider/GPU daily truth upload respecting privacy; client implementation does not verify remote server behavior.” — TRUTH-005-AS-01–006; amount provenance, unknown evidence and external verification — UNPROVEN
- **TRUTH-005-KG-14** `docs/ARCHITECTURE.md:304` — “PARTIAL — Daily/weekly/monthly billing/usage report with unpriced visibility. Failed admin retrieval can leave partial totals; automatic review freshness can invoke LLM work despite older zero-call prose.” — TRUTH-005-AS-01–006; amount provenance, unknown evidence and external verification — UNPROVEN
- **TRUTH-005-KG-15** `docs/ARCHITECTURE.md:311` — “PARTIAL — Vast inventory/history, disappeared-instance recovery, GPU attribution, alert-only compute caps and ledger sync. Forensic remote reconstruction is bounded/heuristic, not complete truth; account top-ups proxy consumed compute and residuals remain unattributed. Never kills jobs.” — TRUTH-005-AS-01–006; amount provenance, unknown evidence and external verification — UNPROVEN
- **TRUTH-005-KG-16** `docs/ARCHITECTURE.md:313` — “PARTIAL — Lambda inventory provider; untimed records and no account billing oracle.” — TRUTH-005-AS-01–006; amount provenance, unknown evidence and external verification — UNPROVEN
- **TRUTH-005-KG-17** `docs/ARCHITECTURE.md:314` — “PARTIAL — RunPod inventory/rates; stopped/untimed gaps, no account truth, API failure can return empty inventory.” — TRUTH-005-AS-01–006; amount provenance, unknown evidence and external verification — UNPROVEN
- **TRUTH-005-KG-18** `docs/ARCHITECTURE.md:315` — “PARTIAL — Modal SDK daily billed source; no SDK is unconfigured and account truth can be unknown.” — TRUTH-005-AS-01–006; amount provenance, unknown evidence and external verification — UNPROVEN
- **TRUTH-005-KG-19** `docs/ARCHITECTURE.md:342` — “PARTIAL — Aggregate client linking, owned scopes, privacy, catalog/calibration/insight/work/status sync, taxonomy, commands and advisory/enforced policy retrieval. Server implementation is outside this tree. GPU sync precedes trust alarm; alarm blocks later ledger upload but unknown/error can continue. Unresolved org ownership uploads nothing.” — TRUTH-005-AS-01–006; amount provenance, unknown evidence and external verification — UNPROVEN

## Open Questions

None recorded.

## Traceability

The receipt allocation note at `docs/ARCHITECTURE.md:280` may be stale: `src/spendguard/analyze/spend_reporting/receipt_tally.py:631` allocates project components by measured plan-usage share and :679 refuses missing/stale bases. `tests/test_receipt_global_dollar_allocation.py:42`, :69 and :86 give partial fixture/CLI/refusal coverage; no execution is claimed. Additional partial coverage: `tests/test_receipt.py:74`, :181; `tests/test_receipt_repo_est_scope.py:35`; `tests/test_receipt_estvalue_counts_text_and_overflow.py:38`; savings provenance `tests/test_decision_why_provenance.py:59`; unknown counterfactual `tests/test_unknown_output_settlement.py:51`; legacy cache `tests/test_cost_integrity_cache_axes.py:89`, :116. `src/spendguard/analyze/reconciliation/cost_integrity.py:157` labels exceeded legacy ceilings UNKNOWN. These do not prove all public-entry scenarios. Accurate presentation does not independently verify underlying amounts.

## Other Context

None.
