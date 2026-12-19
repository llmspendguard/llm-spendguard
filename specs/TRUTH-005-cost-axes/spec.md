# TRUTH-005: Separate cost axes and unknown legacy evidence

## Intent

**Status: DRAFT.** INTENT.md:81-83: “Real dollars are named components — API (per-token) + Subscription (flat plan fee) + Remote (compute). Estimated subscription value is separate after `::`. Guarded savings (measured + counterfactual) is a third, separate axis. None of the three is summed with another.”

## Decision

Owner decisions, 2026-12-15 12:45, 13:02 and 15:06: retain completed records compactly, ship working behaviour and keep reads bounded. Receipt project batching is internal reuse; the public C226 tally signature remains identical to main.

Owner 2026-12-15 12:45 and 13:02: retain past work and ship working behavior while simplifying iteratively. To consolidate superseded branch-only complexity reviews, the sanctioned regenerator's `--reconcile-source` starts from the specified source tree's records and reviews, then records every difference from the current measured files under one justified review for the active Python minor. A deleted file receives a null new value in the review and its separate fact file is removed; an inline record cannot be removed this way and fails closed.

Owner decision, 2026-12-11: legacy rows over the ceiling without cache evidence are unknown, with the gap named.

Owner decision, 2026-12-14: a receipt section shows its content or a visible unavailable line with a scrubbed, bounded reason; affected totals identify exclusions. A source never created is an ordinary empty answer. Machine-readable modes remain valid, deliberate refusals propagate, and a complete receipt preserves the merge-base output byte for byte, including keys, order, dollar figures and exit status. A receipt never truncates silently: display-capped lists name their omitted count, and queue advice counts each pending row once (Owner decision, 2026-12-14). Render-time reads are limited to indexed project rollups and the open-day source; no render-time writes or subprocesses are added. Nonzero exit status for incomplete receipts and the residency contributor cap are deferred.

Owner decisions, 2026-12-15 12:45, 13:02 and 15:06: preserve past records, deliver working space and time improvements, and move bounded live-data maintenance off request paths. The daily rollup keeps exact dirty-day recomputation and compare-and-clear publication; the unused change journal is retired and drained in bounded background batches.

A calls-only database has the same initial receipt generation as a newly initialized empty ledger, allowing lane visibility when initialization occurs during materialization. An existing ledger whose generation schema is unavailable defers publication rather than treating its history as empty (owner decisions 2026-12-15 13:02 and 15:06).

When an individual project's rollup is not ready, the receipt retains the independently computed global lane split and marks that project pending with its real frontier. The background owner continues backfill; missing global rollups still defer publication (owner decisions 2026-12-15 13:02 and 15:06).

Daily memo publication uses the admitted single ledger writer synchronously, within its writer deadline, before subsequent projection maintenance or dirty-day probes proceed. A held writer can therefore produce a deadline rather than an unordered background publication. This preserves the owner decisions of 2026-12-15 12:45, 13:02 and 15:06.

The existing queue owner's tick runs rollup backfill and audit without a new daemon. Each projection initialization, day repair, and audit-state write is admitted synchronously by the same ledger writer and uses the remaining tick deadline; completed day transactions retain resumable progress.

Owner decision, 2026-12-16 23:16: the time-binding guard follows receipt-refresh comparisons into the shared daily, push and receipt rollup readers. Their bounds use normalized SQL parameters, preserving stored legacy day labels for cursor comparisons.

Owner decision, 2026-12-12: Phase A retains the source text and adds indexed VIRTUAL integer UTC-millisecond columns for the event-time query columns: `calls.ts`, `decisions.ts`, `call_io.ts`, `cost_predictions.ts`, and `spend_events.occurred_at`. Naive instants are UTC; day labels remain calendar days rather than instants. This phase does not add mirrors for every timestamp in the ledger. Project and settlement rollup days and their cursor/frontier metadata remain day labels. The owner decisions of 2026-12-15 12:45, 13:02 and 15:06 also require preserving historical records, shipping working behavior, and keeping live-data maintenance bounded and off host request paths.

The timestamp-routing inventory examines every source module and every mutation while sharing unchanged parse and function analysis between checks. Changed functions and module constants are analyzed again. This supports the owner decisions of 2026-12-15 13:02 and 15:06 to ship working behavior and keep tests within time bounds.

Owner requirement, 2026-12-12: the receipt is a glance and renders in milliseconds without ledger scans or writes. Its background owner materialises the receipt's aggregates in the existing cache. The 2026-12-15 decisions above also apply to snapshot maintenance: it belongs off the request path, and the historical ledger remains intact.

The sync rollup reads closed days from the daily rollup and bounds event reads to unclosed days. The background owner migrates and refreshes the projection in resumable batches; sync must not replace missing projection data with a whole-ledger scan. Fingerprint auditing persists its progress, processes a bounded number of days per tick with a separate short read for each day, and records deferral on interruption. These requirements implement the same owner decisions of 2026-12-15 12:45, 13:02 and 15:06.

The receipt est-value projection retains closed-day source and attribution groups, alongside cost-basis measures. The queue maintenance owner backfills and repairs it in resumable, deadline-bounded day batches with fingerprint auditing before refreshing the snapshot; snapshot estimates and basis combine those groups with day-bounded open events. Snapshot refresh defers while closed days are missing or dirty and retains the prior snapshot. When an indexed day-range check proves there are no closed days, or the existing cursor covers all closed days with no dirty days, refresh proceeds without waiting for another maintenance tick; open-day events remain included. Owner decisions 2026-12-15 12:45, 13:02 and 15:06 apply.

Project receipt cells use project-grain closed-day spend, reconciliation, cache-token and settlement projections, combined with bounded open-day ledger reads. The existing queue owner initializes, backfills and repairs these projections through the single writer in resumable, deadline-bounded day transactions, advancing the closed-day generation on publication. An uncovered or dirty requested day defers the cell and names the day; it never falls back to a historical ledger scan. This implements the owner decisions of 2026-12-15 12:45, 13:02 and 15:06.

Project estimate cells follow the same closed-day projection and resumable maintenance pattern as project spend. Corrections advance the shared closed-day change counter; the open accounting day is read from estimate events through a bounded indexed time range. The accounting day uses the configured reporting time zone, UTC by default. The all-project receipt groups its reads rather than repeating them for each project. These requirements implement the owner decisions of 2026-12-15 12:45, 13:02 and 15:06.

Snapshots precompute global cells, not per-project tallies; a receipt reads its current project from indexed closed-day projections and the existing open-day source without writes or historical ledger scans. The all-project view uses grouped reads. Complete receipts retain their rendered bytes. Backfill status covers receipt estimates, project spend and settlement, including contention reasons. The background owner persists partial progress at most once per pass. Workspaces created for delegated runs retain their originating project; a workspace without a known origin is attributed to one named workspace bucket. Existing ledger rows are not rewritten by this change. These requirements implement the owner decisions of 2026-12-15 12:45, 13:02 and 15:06.

The same projection retains the project set and countable intent/day groups for snapshot refresh, preserving their distinct source filters. Every spend-event and call read during refresh is bounded by day or timestamp; closed days use the projection. Maintenance reports backfill progress, deferrals and per-cell receipt timings, and all steps respect the shared tick deadline, in accordance with the owner decisions of 2026-12-15 12:45, 13:02 and 15:06.

The ledger writer advances a monotonic closed-day change counter in the transaction that writes a closed-day rollup or marks a closed day dirty. Receipt maintenance saves completed cells atomically beside the published snapshot and resumes them only for the same open UTC day and counter, within three maintenance intervals. Each cell carries its computation time; publication uses the oldest cell time as its as-of time and removes the partial record. Immediately before replacement, while holding the ledger-writer lease, publication checks both the UTC day and counter again; a changed generation discards the partial, retains the previous snapshot and reports `generation_changed`. Deferrals report completed and total cells. This bounded, resumable work implements the owner decisions of 2026-12-15 12:45, 13:02 and 15:06.

Receipt refresh receives a named share of the tick time still available when it starts, leaving time for subsequent maintenance steps, per the owner decisions of 2026-12-15 12:45, 13:02 and 15:06.

Completed cells from a refresh attempt are checkpointed together once upon deferral; an interrupted process can lose the current attempt, while earlier checkpoints remain intact. Expiry measures time since the latest completed cell, not partial creation. Grouped project assembly, checkpoint serialization and snapshot publication remain unbounded operations; the strict deadline requirement above is not yet established for them (owner decisions 2026-12-15 13:02 and 15:06).

The global build honors the wall-clock deadline inside SQLite. A real-clock synthetic run with 35,000 projects must publish within one five-second tick. These requirements implement the owner decisions of 2026-12-15 at 12:45, 13:02 and 15:06.

Projection maintenance shares its bounded work fairly between forward backfill and dirty-day repair. Audits compare a projection only for days it has already covered, so unbuilt days do not repeatedly generate repair work; covered corruption remains repairable.

A reusable synthetic-ledger probe accepts a scratch home, event and call counts, project, intent and day dimensions, seed and final day. It uses the bulk spend writer, including its audit chain, and the production call writer in bounded transactions, including process provenance and linked routing decisions. For a project-rollup measurement, finish background backfill and count its ticks before measuring every project cell and the total render; compare the archived baseline and changed tree on the same fixture. Compare each project's closed-day rollup with an independent full-ledger Decimal computation, including every project and closed day. The probe accepts seeded shares of incomplete calls, external spend and meta spend; the regular suite populates each and compares countable spend, external and meta amounts, and incomplete settlement counts and known input floors at small scale. This measurement supports the owner's 2026-12-15 12:45 retention, 13:02 working-behavior and 15:06 time-bound efficiency decisions; it does not move full-ledger work onto a host request path.

## Functional Requirements

- **TRUTH-005-FR-01** Show actual API, subscription and remote components as real dollars, estimated subscription value separately, and guarded savings separately; never add the axes together.
- **TRUTH-005-FR-12** Receipt rendering consumes a compact background-materialised global snapshot, including its as-of time, and reads requested project cells from indexed rollups and the open-day source. It does not write files, refresh lane values, start subprocesses, or fall back to a historical ledger scan. A missing or stale snapshot and an incomplete project frontier are identified explicitly. Snapshot queue reads use read-only connections without writer leases, schema or migration writes, or lock-holder files.
- **TRUTH-005-FR-14** The Stop hook independently checks the current conversation transcript for its compaction warning even when the receipt snapshot is absent. Its transcript read is bounded, its per-session transient debounce lock is nonblocking, and unavailable state suppresses the advisory rather than delaying the hook. The warning reports the current transcript model’s priced cache-read estimate per turn when available, and each session migrates its legacy debounce mark once so an upgrade does not repeat a warning. Owner decisions 2026-12-15 12:45, 13:02 and 15:06 apply.
- **TRUTH-005-FR-13** The existing background queue owner attempts the receipt refresh at most once per configured interval, using the remaining maintenance tick budget and deadline-interruptible ledger reads. Expiry records `deferred` and leaves the previous snapshot byte-identical. A complete snapshot is staged in the same directory, fsynced and atomically replaced, with the directory synced. Owner decisions 2026-12-15 12:45, 13:02 and 15:06 apply.
- **TRUTH-005-FR-02** Report legacy rows over the ceiling without cache evidence as unknown and name the missing evidence.

- **TRUTH-005-FR-03** Distinguish measured savings from counterfactual savings and avoided-overage dollars from quota-preserved value (INTENT.md § What it does).
- **TRUTH-005-FR-04** Preserve client-computed `spend_micros` on the server without repricing and scope rollups to the connection's projects/org (INTENT.md § Boundary with the server).
- **TRUTH-005-FR-05** **PROPOSED allocation policy:** for a project and reporting period, allocate observed shared subscription, remote and external costs using that project's measured plan usage divided by total measured plan usage for the same period. Label assumed fees as assumed; refuse a numerical allocation when the basis is missing or stale. This denominator and its application to all shared components are design choices, not an owner decision.


- **TRUTH-005-FR-06** Each receipt section reports content or an unavailable, stale or truncated outcome with the reason and omitted count, or count unknown; failure of one reader does not hide other sections. Read and render failures name the unavailable section and a scrubbed bounded reason, inform the incomplete notice, and name exclusions from affected totals. A source that has never existed is an ordinary empty read; a corrupt or failed read is unavailable. Deliberate refusals propagate.
- **TRUTH-005-FR-07** Receipts exit zero, including incomplete receipts; the body identifies incompleteness. A nonzero status is deferred until callers are proven to retain the output.
- **TRUTH-005-FR-08** Every capped receipt list reports its exact omitted count.
- **TRUTH-005-FR-09** Queue advice identifies runnable, failed and gate-blocked rows accurately, including overlapping states.
- **TRUTH-005-FR-10** Cached leak, residency and batch completeness evidence reports its age when stale; visibility changes add no render-time reads, writes or subprocesses.
- **TRUTH-005-FR-11** A receipt section supplies its real content or a visible unavailable line with a scrubbed, single-line, bounded reason. Totals name unavailable exclusions; machine-readable output remains valid; deliberate refusals propagate.
- **TRUTH-005-FR-12** A complete receipt preserves merge-base bytes and exit status in text, line, JSON and stop-hook modes. The exceptions are the omitted count on a capped list and the corrected queue count (Owner decision, 2026-12-14).
- **TRUTH-005-FR-13** Sync's daily projection preserves every grouping dimension, sum and null semantics of the event rollup while avoiding unbounded event reads. Incomplete or dirty projection data is deferred until background repair.
- **TRUTH-005-FR-14** A fingerprint audit resumes after its last completed day across ticks and interruptions, and records deferred work until a complete sweep finishes.

## Acceptance Scenarios

Fixtures use independently supplied numbers; individual scenarios state their proving tests and coverage.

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
- **TRUTH-005-AS-13**
  - Given: the ungated-intent reader exceeds its budget while other readers succeed.
  - When: Run `spendguard receipt`.
  - Then: the section is unavailable with count unknown, all other sections remain, and the receipt identifies itself as incomplete (exit status remains zero). 
  - Oracle: complete section set, explicit failure and an incomplete notice.
  - Entry point: `spendguard receipt`
  - Proving test: `tests/test_receipt_section_failures_stage1.py::test_receipt_render_failure_keeps_later_sections`; PARTIAL (render failure, not reader timeout)
- **TRUTH-005-AS-14**
  - Given: each receipt reader raises in turn.
  - When: Run `spendguard receipt` for each failure.
  - Then: every run preserves the successful run's section set, identifies the failed section, and identifies itself as incomplete (exit status remains zero).
  - Oracle: section set and incomplete notice match the stated contract.
  - Entry point: `spendguard receipt`
  - Proving tests: `tests/test_receipt_section_failures_stage1.py::test_receipt_render_failure_keeps_later_sections`, `tests/test_receipt_section_failures_stage1.py::test_receipt_lane_reader_errors_are_visible`; PARTIAL (the listed tests cover render and lane-reader failures).
- **TRUTH-005-AS-15**
  - Given: a team has more projects than the display limit.
  - When: Render the receipt tree.
  - Then: the exact omitted project count is printed.
  - Oracle: displayed omission count equals projects beyond the limit.
  - Entry point: `receipt_render.render_tree`
  - Proving test: `tests/test_receipt_visibility_stage1.py::test_receipt_project_omission_count`; PROVED at renderer seam
- **TRUTH-005-AS-16**
  - Given: failed, gate-blocked, runnable, parked, leased and overlapping queue rows.
  - When: Render queue receipt diagnostics.
  - Then: queue rows are counted once and the queue line retains the reference layout.
  - Oracle: the row count and complete queue line match the fixture.
  - Entry point: `lane_queue._queue_receipt_visibility_lines`
  - Proving tests: `tests/test_receipt_visibility_stage1.py::test_receipt_queue_advice_by_state` and `tests/test_receipt_visibility_stage1.py::test_receipt_parked_ungated_rows_counted_once`, `tests/test_receipt_visibility_stage1.py::test_receipt_queue_line_matches_frozen_reference_layout` and `tests/test_receipt_section_failures_stage1.py::test_queue_warning_signature_matches_reference`.
- **TRUTH-005-AS-17**
  - Given: an exception in a receipt reader or renderer and independent sections that succeed.
  - When: Run `spendguard receipt`, including its machine-readable modes.
  - Then: the failed section is named with a scrubbed, bounded reason; other sections remain, exclusions are named and machine-readable output remains valid. Deliberate refusals propagate.
  - Oracle: visible unavailable section, named exclusions and valid output without suppressing independent sections or refusals.
  - Entry point: `spendguard receipt`
  - Proving tests: `tests/test_receipt_section_failures_stage1.py`, `tests/test_receipt_component_independence_stage2.py`, `tests/test_receipt_tally_read_failures_stage3.py`, `tests/test_receipt_queue_collector_stage4.py`, `tests/test_receipt_reporting_read_failures_stage5.py`, `tests/test_receipt_scope_discovery_failures_stage6.py`, `tests/test_receipt_closing_read_failures.py`, `tests/test_receipt_basis_error_sanitization.py`, `tests/test_receipt_exception_structure_guard.py`; includes the structural guard and stop-refresh diagnostic.
- **TRUTH-005-AS-18**
  - Given: a complete receipt with every source available or never created.
  - When: Render text, line, JSON and stop-hook output.
  - Then: bytes, keys, order, dollar figures and exit status match the frozen merge-base reference.
  - Oracle: exact output and exit-status equality.
  - Entry point: `spendguard receipt`
  - Proving tests: `tests/test_receipt_provenance_regressions.py`, `tests/test_receipt_section_failures_stage1.py`; PARTIAL (not all modes have reference equality tests; Owner decision, 2026-12-14).

## Known Gaps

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

- **TRUTH-005-OQ-01** Deferred: ungated-intent reader timeout (TRUTH-005-AS-13).
- **TRUTH-005-OQ-02** Deferred: exhaustive per-reader containment (TRUTH-005-AS-14).
- **TRUTH-005-OQ-03** Deferred: cached residency contributor cap.
- **TRUTH-005-OQ-04** Deferred to snapshot stage: proof render cost did not rise.
- **TRUTH-005-OQ-05** Deferred: nonzero exit for incomplete receipts until all callers prove they display it. Exit remains zero; body reports incompleteness.

## Traceability

The receipt allocation note at `docs/ARCHITECTURE.md:280` may be stale: `src/spendguard/analyze/spend_reporting/receipt_tally.py:631` allocates project components by measured plan-usage share and :679 refuses missing/stale bases. `tests/test_receipt_global_dollar_allocation.py:42`, :69 and :86 give partial fixture/CLI/refusal coverage; no execution is claimed. Additional partial coverage: `tests/test_receipt.py:74`, :181; `tests/test_receipt_repo_est_scope.py:35`; `tests/test_receipt_estvalue_counts_text_and_overflow.py:38`; savings provenance `tests/test_decision_why_provenance.py:59`; unknown counterfactual `tests/test_unknown_output_settlement.py:51`; legacy cache `tests/test_cost_integrity_cache_axes.py:89`, :116. `src/spendguard/analyze/reconciliation/cost_integrity.py:157` labels exceeded legacy ceilings UNKNOWN. These do not prove all public-entry scenarios. Accurate presentation does not independently verify underlying amounts.

## Other Context

Owner 2026-12-15 13:02 and 15:06: the live external receipt component reads the earliest of its overlapping reporting windows once and derives each window from those daily totals, retaining current ledger visibility while avoiding repeated reads.

Owner 2026-12-15 13:02 and 15:06: ship working behavior and improve time and space efficiency. A scoped receipt estimate uses one consistent set of estimate rows for its total and cells; later calls must read fresh rows. The receipt scale probe profiles snapshot construction and compares raw-ledger aggregates with the snapshot, but its shared tally assembly and allocation-refusal fixture do not establish independent full-tally parity or a strict deadline.
