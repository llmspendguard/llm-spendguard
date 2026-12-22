# TRUTH-001: Provider truth and completeness

## Intent

> “Reconciles the local ledger to the provider's real bill across batch · realtime · GPU, and reconstructs realtime spend WITHOUT a provider admin key — agentically, from conversation token records” (`INTENT.md:54-56`; emphasis omitted).

## Decision

- The owner-maintained `spendguard-reconcile/SKILL.md`, sections 1 and 1b, requires reporting provider errors as partial and accounting for batches before claiming completeness. Treating all unavailable evidence as unknown is a broader **PROPOSED** rule.
- **Owner decision, 2026-12-11:** Batch completeness is judged for the reconciled period. Unaccounted batches outside it remain visible as standing named gaps with unknown cost and do not make that period incomplete.
- Keep residuals visible, and distinguish measurement mechanisms and their confidence (README.md:31–32; docs/ACCURACY.md:17–21, 34–35).
- INTENT.md § What it does requires conversation-token reconstruction without an admin key; lower-priority conflicting descriptions do not defer that requirement.
- **Owner delegated; orchestrator’s choice, 2026-12-11:** Label a reconstructed record as reconstructed and name its sources; attach numeric confidence only when a consumer needs it.
- **Owner decision, 2026-12-11:** For realtime calls the promise is the estimate. When the provider returns no usage, estimated usage is allowed and the record is labelled estimated, not actual.

## Functional Requirements

- **Incremental plan-usage scan** (owner decisions, 2026-12-15 12:45, 13:02 and 15:06): Retain rebuildable per-transcript facts and a resumable complete-line offset; merge in path and file order with first-message ownership, pricing stored token usage at merge time. Report files completed, files total and bytes read through the existing sync phase, and checkpoint Codex progress at bounded intervals. An unchanged transcript is not opened; removed or replaced transcripts lose their old facts. Preserve the existing overage cache isolation behavior.
- **Session fact cache ownership and completeness** (owner decisions, 2026-12-15 12:45, 13:02 and 15:06): One process owns the cache from before listing through merge. A contender waits only for a configured bound, then reports and streams without the shared cache. Cache cleanup is scoped to the configured transcript root; a directory listing failure is a named incomplete-source gap and does not remove facts below the unreadable directory. Each listed file must be represented by a complete row or read again. File identity includes device, inode, size, modification time and inode change time; compare the open file and current path after reading, retry a bounded number of times, and report a repeatedly changing file. Batch commits for small files within configured byte and elapsed-time bounds; checkpoint within large files, so interruption loses only the uncommitted batch. Merge scratch data lives in SQLite temporary storage, must not grow resident memory with unique message IDs, and must disappear after process death. Cache upgrades preserve the released schema's ability to read and write the same file.
- **Transcript completeness and sync progress** (2026-12-15 12:45, 13:02 and 15:06): Preserve valid transcript records when a JSONL line is malformed, and retain records readable after ignoring invalid UTF-8 bytes. Report one line per reader pass with the file and each gap kind's count and first and last line numbers, without content; name unreadable files as gaps. Report observed gaps when a reader is closed early. Extract batch context using bounded windows while preserving the prior output. Record sync phase starts and finishes in the existing job status as they occur; report time between phases as between phases after the last completed phase, and name a current phase and elapsed time only when its record is current. These operations do not scan the ledger on a host request path.
- The chat phase includes the opt-in check as well as the chat loop. The declared phase order follows execution, with the plan usage basis refreshed before readiness; conditional phases and early returns may omit later phases.
- **Provider GET resilience** (owner decisions, 2026-12-15 12:45, 13:02 and 15:06): Bound provider GET retries, DNS resolution, connection setup and body reads by a deadline; allow at most one in-flight resolution per host, retry transient transport failures while preserving named provider errors on exhaustion, and reuse the same reconciliation listing for true-down.
- **Reconciliation read efficiency** (owner decisions, 2026-12-15 12:45, 13:02 and 15:06): Retain historical spend records while reading the reconciliation period through the existing day index. Bound SQLite execution as well as chunk processing by the read deadline, and retain per-read elapsed time and row counts for inspection across processes. Offline estimate and ownership scans use the configurable bulk read budget, defaulting to the maintenance lifetime instead of the interactive deadline.
- **Anthropic legacy repair** (owner decisions, 2026-12-15 12:45, 13:02 and 15:06): Within the bounded refresh, attempt pending legacy batches in the reconciliation period before out-of-period records, in creation order. If in-period work exceeds the limit, continue across refreshes and report the remaining in-period count. An ended batch without a results URL is a named `legacy_results_unavailable` gap and is not retried. Preserve historical records; provider results unavailable for repair are not evidence of zero cost.

- **TRUTH-001-FR-01**: Reconciliation must compare recorded spend against provider billing across batch and remote compute; for realtime the promise is an estimate where provider billing evidence is unavailable. (INTENT.md:54–55; docs/AGENTIC.md:21–35)
- **TRUTH-001-FR-02**: The comparison must show the residual between provider truth and accounted spend rather than absorbing it silently. (README.md:31–32; docs/ACCURACY.md:27–35)
- **TRUTH-001-FR-03**: Provider errors must be reported as partial, and batch completeness must account for every batch within the reconciled period, including silent omissions. Use the same UTC placement day for completeness and dollars, with both boundary days included. An unaccounted batch in the period makes it incomplete and totals are withheld; an all-time reconciliation includes every batch. Each result separately reports out-of-period unaccounted batches as standing named gaps, including count, earliest and latest placement days, completed request count, provider and endpoint/model where known. Their cost is UNKNOWN, never zero or included in a total. A legacy stored result without this structure reports the standing gap as not evaluated. (Owner decision, 2026-12-11; owner-maintained `spendguard-reconcile/SKILL.md`, sections 1 and 1b.) **PROPOSED broader rule:** no incomplete provider fetch of any kind is presented as a complete comparison.
- **TRUTH-001-FR-04**: Other-machine realtime without available evidence must be UNKNOWN rather than zero (`docs/ACCURACY.md:63-64`); missing admin access alone does not preclude reconstruction from available conversation tokens. **PROPOSED broader rule:** report all unavailable provider evidence as unknown rather than zero.
- **TRUTH-001-FR-05**: Reconciliation must identify the mechanism of a reported amount. Label reconstructed records as reconstructed and name their sources; attach numeric confidence only when a consumer needs it. (Owner delegated; orchestrator’s choice, 2026-12-11.)
- **TRUTH-001-FR-06**: Captured spend plus additional attribution must not exceed independent provider truth for the same provider, source and period or duplicate captured spend. (docs/AGENTIC.md:34–35,63–65)

- **TRUTH-001-FR-07**: Discover pre-ledger, ungated and remote spend; reconstruct historical realtime agentically from available conversation-token records without an admin key, with host and period boundaries and estimate provenance (INTENT.md § What it does).
- **TRUTH-001-FR-08**: Ground project/org attribution independently in known repositories and isolate shared-account and non-owner scopes; do not upload outside the connection's projects or org (INTENT.md § Boundary with the server).
- **TRUTH-001-FR-09**: The server stores client-attested `spend_micros` exactly, without repricing, in the connection's project/org scope (INTENT.md § Boundary with the server).

- **TRUTH-001-FR-10**: When a provider returns no usage for a realtime call, estimated usage is allowed; label the record estimated and do not present it as provider actual. (Owner decision, 2026-12-11.)

## Acceptance Scenarios

- **TRUTH-001-AS-31** (Owner decisions, 2026-12-15 12:45, 13:02 and 15:06): Given more old pending legacy batches than the refresh limit and pending in-period batches, the first bounded refresh attempts the in-period batches first. When those exceed the limit, subsequent refreshes progress in creation order and report the remaining in-period count. Proving test: `tests/test_anthropic_legacy_refresh.py`.
- **TRUTH-001-AS-32** (Owner decisions, 2026-12-15 12:45, 13:02 and 15:06): An ended legacy batch without a results URL becomes a `legacy_results_unavailable` named gap and subsequent refreshes do not retry it. Proving test: `tests/test_anthropic_legacy_refresh.py`.

- **TRUTH-001-AS-26** (Owner decision, 2026-12-11; Owner decision, 2026-12-12): Anthropic succeeded results are verified only when every succeeded result is priced; missing results are unaccounted and missing counts or absent cached batches are coverage unverified. Proving test: `tests/test_anthropic_coverage_check.py`.
- **TRUTH-001-AS-27** (Owner decision, 2026-12-11): Anthropic gaps use the OpenAI UTC creation-day placement: in-period gaps make the verdict incomplete, outside gaps remain named, and unplaceable timestamps fail closed. Proving test: `tests/test_anthropic_coverage_check.py`.
- **TRUTH-001-AS-28** (Owner decision, 2026-12-11): The stored and rendered verdict names Anthropic evaluated when its list was read, otherwise not evaluated with a reason. Proving test: `tests/test_anthropic_coverage_check.py`.
- **TRUTH-001-AS-29** (Owner decision, 2026-12-12): Measured Anthropic dollars remain counted when coverage is unverified, and existing reconciliation dollar writes retain their values. Proving test: `tests/test_anthropic_coverage_check.py` and `tests/test_anthropic_legacy_refresh.py`.
- **TRUTH-001-AS-30** (Owner decision, 2026-12-11): A batch whose results cannot be read is named unaccounted when it has succeeded requests; strict fetch still raises. Proving test: `tests/test_anthropic_coverage_check.py`.

- **TRUTH-001-AS-21** (Owner decision, 2026-12-11): Given a completed batch without usage and priced provider dollars equal to ledger dollars, reconcile-ledger names the in-period unaccounted batch or out-of-period standing gap and agrees with saas reconcile and saas audit for the same period. Unknown cost is never added to a total.
- **TRUTH-001-AS-22** (Owner decision, 2026-12-11): After a reconciliation, default doctor and MCP health show its stored batch verdict with its period and age, separately from priced-batch dollar coverage. With no verdict, they say batch completeness is not evaluated.
- **TRUTH-001-AS-23** (Owner decision, 2026-12-11): A stored verdict for period A is never represented as a verdict for period B.
- **TRUTH-001-AS-24** (Owner decision, 2026-12-11): Default doctor and MCP health make no provider call and read no whole ledger to display these results.
- **TRUTH-001-AS-25** (Owner decision, 2026-12-11): A reconciliation that could not evaluate a provider stores and reports not evaluated with the reason, never a clean verdict.

- **TRUTH-001-AS-01**
  - Given: Independent provider and ledger amounts in the same period are 100/70 batch, 80/60 realtime and 50/40 remote.
  - When: Run reconciliation.
  - Then: The recorded amounts and residuals are visible.
  - Oracle: (FR-001, FR-002; `spendguard reconcile all`): Given independent provider/ledger amounts of 100/70 batch, 80/60 realtime and 50/40 remote in the same period, when run, then the oracle is respective recorded amounts 70, 60, 40 and residuals 30, 20, 10.
  - Entry point: `spendguard reconcile all`
  - Proving test: none yet
  - Core gate: yes
  - Reason: Independent billing comparison and residuals directly test reconciliation where provider truth is available.

- **TRUTH-001-AS-02**
  - Given: Provider A returns all batches and provider B errors.
  - When: Run the audit.
  - Then: B is unknown and the overall fetch is incomplete.
  - Oracle: (FR-003, FR-004; `spendguard saas audit`): Given provider A returns all its batches and provider B errors, when audited, then the oracle identifies B as unknown and the overall fetch as incomplete.
  - Entry point: `spendguard saas audit`
  - Proving test: none yet
  - Core gate: yes
  - Reason: A failed provider must not be reported as complete evidence.

- **TRUTH-001-AS-03**
  - Given: Other-machine realtime evidence is unavailable without an admin key.
  - When: Run trust.
  - Then: The unavailable source is unknown.
  - Oracle: (FR-004; `spendguard trust`): Given other-machine realtime evidence is unavailable without an admin key, when trust runs, then the oracle labels that source UNKNOWN, not zero or complete.
  - Entry point: `spendguard trust`
  - Proving test: none yet

- **TRUTH-001-AS-04**
  - Given: Independent batch actual is 100 and fixture realtime estimate is 60.
  - When: Report the amounts.
  - Then: Their different mechanisms and confidence are labelled.
  - Oracle: (FR-005; `spendguard reconcile all`): Given an independently supplied batch actual of 100 and a fixture realtime estimate of 60, when reported, then the oracle labels the former provider-billed actual and the latter a reconstructed estimate, identifies conversation token records as its source, and attaches numeric confidence only for a consumer that needs it. The reconstruction uses those records without an admin key.
  - Entry point: `spendguard reconcile all`
  - Proving test: none yet

- **TRUTH-001-AS-05**
  - Given: Independent truth is 30 for one provider, source and period; 10 is captured and two candidate attributions each claim 15 for the same uncaptured evidence.
  - When: Attribute the gap.
  - Then: Attribution does not duplicate captured spend or exceed independent truth.
  - Oracle: (FR-006; `spendguard reconcile all`): Given independently supplied truth of 30 for one provider, source and period, 10 already captured, and two candidate attributions of 15 each for the same uncaptured evidence, when the gap is attributed, then the oracle is additional attribution 15, total accounted 25 and residual 5: captured plus additional attribution ≤ independent truth without duplication.
  - Entry point: `spendguard reconcile all`
  - Proving test: none yet

- **TRUTH-001-AS-06**
  - Given: Two billed batches appear on separate pages in an independent enumeration, but a successful fetch silently returns only the first.
  - When: Audit against the independent enumeration.
  - Then: The missing batch is identified and completeness is denied.
  - Oracle: (FR-003; `spendguard saas audit`): Given an independently enumerated fixture with two billed batches on separate pages but a successful fetch that silently returns only the first, when audited against the independent enumeration, then the oracle is incomplete with the omitted batch identified; it must not report complete.
  - Entry point: `spendguard saas audit`
  - Proving test: none yet

- **TRUTH-001-AS-07**
  - Given: Independent remote billed truth is 100 and incomplete inventory accounts for 60.
  - When: Report trust.
  - Then: The residual and incomplete inventory coverage are visible.
  - Oracle: (FR-003, FR-004; `spendguard trust`): Given independently billed remote truth of 100 and incomplete inventory accounting for 60, when trust is reported, then truth is 100, accounted is 60, residual is 40 and inventory coverage is incomplete. **UNPROVEN.**
  - Entry point: `spendguard trust`
  - Proving test: none yet

- **TRUTH-001-AS-08**
  - Given: Project A in org X submits client-attested `spend_micros=1250000`; server pricing would produce 2000000.
  - When: Read the server record independently.
  - Then: The server retains the attested value and excludes project B outside the connection.
  - Oracle: (FR-001, FR-002; `spendguard saas crosscheck`): Given project A in org X submits client-attested `spend_micros=1250000` and the server price would produce 2000000, when the server record is independently read, then it retains 1250000 in A/X; no record is sent for project B outside the connection. **UNPROVEN.**
  - Entry point: `spendguard saas crosscheck`
  - Proving test: none yet

- **TRUTH-001-AS-09**
  - Given: Host A’s pre-ledger conversation records for period P independently specify 1000 input and 500 output tokens at fixture rates yielding 3 units; host B has no records.
  - When: Reconstruct without an admin key.
  - Then: A’s estimate and B’s unknown status are distinguished.
  - Oracle: (FR-007; `spendguard reconcile all`): Given host A's pre-ledger conversation records for period P independently specify 1000 input and 500 output tokens at fixture rates yielding 3 units, and host B has no records, when reconstructed without an admin key, then A/P is 3 estimated units and B is UNKNOWN. **UNPROVEN.**
  - Entry point: `spendguard reconcile all`
  - Proving test: none yet

- **TRUTH-001-AS-10**
  - Given: Known repo A belongs to org X and repo B to org Y; a shared-account connection is scoped only to X.
  - When: Sync records worth 10 and 20 respectively.
  - Then: Only the in-scope record is uploaded.
  - Oracle: (FR-008; `spendguard saas sync`): Given independently known repo A belongs to org X and repo B to org Y, with a connection scoped only to X and a shared account, when syncing records worth 10 and 20 respectively, then only A's 10 is uploaded to X; B's 20 is not uploaded. **UNPROVEN.**
  - Entry point: `spendguard saas sync`
  - Proving test: none yet

- **TRUTH-001-AS-11**
  - Given: Provider B has an existing correction of 7 and its fetch fails after A succeeds.
  - When: Run sync.
  - Then: B remains partial and its correction is preserved.
  - Oracle: (FR-003; `spendguard reconcile-ledger`): Given existing provider B correction 7 and B fetch fails after A succeeds, when sync runs, then B's correction remains 7 and B is partial. **UNPROVEN.**
  - Entry point: `spendguard reconcile-ledger`
  - Proving test: none yet

- **TRUTH-001-AS-12**
  - Given: Billed consumption is 40 and account top-ups are 100.
  - When: Run the report.
  - Then: Consumption and top-ups remain separate.
  - Oracle: (FR-001; `spendguard report`): Given known billed consumption 40 and account top-ups 100, when reported, then consumption is 40 and top-ups are 100 separately, never 100 consumption. **UNPROVEN.**
  - Entry point: `spendguard report`
  - Proving test: none yet

- **TRUTH-001-AS-13**
  - Given: Provider A reports 40 and provider B’s admin fetch fails.
  - When: Run the report.
  - Then: The unavailable provider and partial total are visible.
  - Oracle: (FR-003; `spendguard report`): Given provider A reports 40 and provider B's admin fetch fails, the report displays A=40 and B=UNKNOWN with overall total marked partial. **UNPROVEN.**
  - Entry point: `spendguard report`
  - Proving test: none yet

- **TRUTH-001-AS-14**
  - Given: Remote inventory contains one instance with captured cost 10 but no billing oracle.
  - When: Run trust.
  - Then: Captured cost and unknown billing truth are distinguished.
  - Oracle: (FR-004; `spendguard trust`; PROPOSED broader unknown rule): Given a remote inventory of one instance with captured cost 10 but no billing oracle, trust reports captured 10 and billing truth UNKNOWN. **UNPROVEN.**
  - Entry point: `spendguard trust`
  - Proving test: none yet

- **TRUTH-001-AS-15**
  - Given: A realtime provider response contains no usage, and available request evidence supports an estimate of 60 units.
  - When: Capture and reconcile the call.
  - Then: The record contains estimated usage and is labelled estimated, not provider actual.
  - Oracle: The record reports 60 estimated units and does not report them as provider-returned usage or an actual bill.
  - Entry point: realtime capture and `spendguard reconcile all`; FR-01, FR-10
  - Proving test: none yet

- **TRUTH-001-AS-16**
  - Given: A batch placed inside the reconciled period has completed requests but no usable usage.
  - When: Reconcile the period.
  - Then: The period is incomplete and totals are withheld.
  - Oracle: (FR-003) The in-period batch is unaccounted, completeness is false and totals are not reported as complete.
  - Entry point: `spendguard saas reconcile`
  - Proving test: none yet

- **TRUTH-001-AS-17**
  - Given: All batches inside a period are accounted for, and an out-of-period batch has completed requests but no usable usage.
  - When: Reconcile the period.
  - Then: The period is complete and the out-of-period batch is a standing named gap.
  - Oracle: (FR-003) The gap reports its count, placement-day range, completed requests, provider, known endpoint/model and UNKNOWN cost; no total includes the gap or renders its cost as zero.
  - Entry point: `spendguard saas reconcile`
  - Proving test: none yet

- **TRUTH-001-AS-18**
  - Given: Unaccounted batches are placed on the first and last UTC days of a period.
  - When: Reconcile that period.
  - Then: Both boundary batches are inside the period and completeness is false.
  - Oracle: (FR-003) Both placement days are included using the same rule as dollar placement.
  - Entry point: `spendguard saas reconcile`
  - Proving test: none yet

- **TRUTH-001-AS-19**
  - Given: An unaccounted batch exists.
  - When: Reconcile all time without period bounds.
  - Then: The reconciliation is incomplete and totals are withheld.
  - Oracle: (FR-003) The batch is in scope for all time and cannot become an out-of-period standing gap.
  - Entry point: `spendguard saas reconcile`
  - Proving test: none yet

- **TRUTH-001-AS-20**
  - Given: A stored reconciliation predates the standing-gap structure.
  - When: Read its completeness result.
  - Then: The standing gap is reported as not evaluated.
  - Oracle: (FR-003) Missing standing-gap evidence is not presented as an empty gap or zero cost.
  - Entry point: reconciliation result readers
  - Proving test: none yet

## Known Gaps

- **TRUTH-001-KG-01** `docs/ARCHITECTURE.md:296`, reconcile **PARTIAL**: “not every cost category has a truth adapter.” — TRUTH-001-AS-07 — UNPROVEN: categories without an adapter remain unknown.
- **TRUTH-001-KG-02** `docs/ARCHITECTURE.md:165`, ledger_sync **PARTIAL**: “Realtime evidence is cached/forensic with representative project attribution, not comprehensive provider billing truth. Some fetch failures lack full completeness flags; correction clearing can precede failed-provider skips.” — TRUTH-001-AS-02 — UNPROVEN: a provider error must leave the comparison incomplete.
- **TRUTH-001-KG-03** `docs/ARCHITECTURE.md:304`, report **PARTIAL**: “Failed admin retrieval can leave partial totals” — TRUTH-001-AS-02 — UNPROVEN: partial totals must not appear complete.
- **TRUTH-001-KG-04** `docs/ARCHITECTURE.md:311`, resources **PARTIAL**: “Forensic remote reconstruction is bounded/heuristic, not complete truth; account top-ups proxy consumed compute and residuals remain unattributed.” — TRUTH-001-AS-01 — UNPROVEN: independent remote truth and residual must be visible.
- **TRUTH-001-KG-05** `docs/ARCHITECTURE.md:313`, lambda_adapter **PARTIAL**: “untimed records and no account billing oracle.” — TRUTH-001-AS-07 — UNPROVEN: unavailable account truth is named unknown.
- **TRUTH-001-KG-06** `docs/ARCHITECTURE.md:314`, runpod_adapter **PARTIAL**: “stopped/untimed gaps, no account truth, API failure can return empty inventory.” — TRUTH-001-AS-07 — UNPROVEN: unavailable inventory and billing truth are named gaps.
- **TRUTH-001-KG-07** `docs/ARCHITECTURE.md:315`, modal_adapter **PARTIAL**: “no SDK is unconfigured and account truth can be unknown.” — TRUTH-001-AS-07 — UNPROVEN: unknown account truth is not zero.
- **TRUTH-001-KG-08** `docs/ARCHITECTURE.md:301`, truth **PARTIAL**: “client implementation does not verify remote server behavior.” — TRUTH-001-AS-08 — UNPROVEN: client and server records agree without re-derivation.
- **TRUTH-001-KG-09** `docs/ARCHITECTURE.md:143` — “PARTIAL — SDK interception for OpenAI/Anthropic realtime, Responses, embeddings, batches and streaming, plus budgets, explicit refusals, external-cost gate and accepted-batch booking. Incidental errors can fail open. `require()` proves at least one patch when SDKs are present, not every surface; no installed SDK passes vacuously. Unknown prices are loudly recorded as unpriced zero, not invented. Abandoned streams and fine-tuning training cost are not fully captured.” — TRUTH-001-AS-01/009–012; upstream capture and server limits; see TRUTH-003 ledger scenarios and TRUTH-005 cost-axis scenarios — UNPROVEN
- **TRUTH-001-KG-10** `docs/ARCHITECTURE.md:166` — “PARTIAL — Best-effort httpx/requests/urllib response capture with SDK duplicate suppression. **Capture only, no pre-spend enforcement**; streams and some oversized/unknown-length bodies are skipped.” — TRUTH-001-AS-01/009–012; upstream capture and server limits; see TRUTH-003 ledger scenarios and TRUTH-005 cost-axis scenarios — UNPROVEN
- **TRUTH-001-KG-11** `docs/ARCHITECTURE.md:170` — “PARTIAL — Stable trace/span deduplicated exported-cost or priced-token ingestion. Cache token metadata affects price but is not fully forwarded; candidate counts can include deduplicated rows.” — TRUTH-001-AS-01/009–012; upstream capture and server limits; see TRUTH-003 ledger scenarios and TRUTH-005 cost-axis scenarios — UNPROVEN
- **TRUTH-001-KG-12** `docs/ARCHITECTURE.md:187` — “PARTIAL — Layered curated/user/synced pricing, provenance, normalization, token/unit/batch cost, catalog/live/learned ceilings and freshness checks. Unknown cost produces zero plus explicit unpriced tracking. Automatic semantic catalog mapping is a STUB returning None.” — TRUTH-001-AS-01/009–012; upstream capture and server limits; see TRUTH-003 ledger scenarios and TRUTH-005 cost-axis scenarios — UNPROVEN
- **TRUTH-001-KG-13** `docs/ARCHITECTURE.md:239` — “PARTIAL — OpenAI completed/cancelled and Anthropic history backfill with intent linkage/dedup. Later model groups in a multi-model Anthropic batch can be skipped.” — TRUTH-001-AS-01/009–012; upstream capture and server limits; see TRUTH-003 ledger scenarios and TRUTH-005 cost-axis scenarios — UNPROVEN
- **TRUTH-001-KG-14** `docs/ARCHITECTURE.md:264` — “PARTIAL — Incremental transcript usage, classification, invoice/overage ingestion, window attribution and context trajectories. Covered chat has billed zero and separate estimated value; inferred overage is provisional until invoices replace it. Story classification uses clipped excerpts.” — TRUTH-001-AS-01/009–012; upstream capture and server limits; see TRUTH-003 ledger scenarios and TRUTH-005 cost-axis scenarios — UNPROVEN
- **TRUTH-001-KG-15** `docs/ARCHITECTURE.md:265` — “PARTIAL — Codex usage import, project classification, daily value and sync; final session model can misprice mixed-model usage.” — TRUTH-001-AS-01/009–012; upstream capture and server limits; see TRUTH-003 ledger scenarios and TRUTH-005 cost-axis scenarios — UNPROVEN
- **TRUTH-001-KG-16** `docs/ARCHITECTURE.md:266` — “PARTIAL — Browser-cookie/internal-API chat import, estimated text/image value, classification and consented sync/loop. Estimates are proxies; classifications use snippets, and watermark advancement after failures can omit retries.” — TRUTH-001-AS-01/009–012; upstream capture and server limits; see TRUTH-003 ledger scenarios and TRUTH-005 cost-axis scenarios — UNPROVEN
- **TRUTH-001-KG-17** `docs/ARCHITECTURE.md:268` — “PARTIAL — Canonical org/team/project resolution, human precedence, batch links, session chunks, segments and realtime/GPU attribution. Whole contiguous session chunks coexist with legacy clipped classifiers/index/synthesis. Segmentation uses every user record rather than an ask classifier; realtime tallies are explicit lower bounds.” — TRUTH-001-AS-01/009–012; upstream capture and server limits; see TRUTH-003 ledger scenarios and TRUTH-005 cost-axis scenarios — UNPROVEN
- **TRUTH-001-KG-18** `docs/ARCHITECTURE.md:318` — “PARTIAL — Success-callback accounting, skipping already-gated SDK paths; capture only, not pre-spend enforcement.” — TRUTH-001-AS-01/009–012; upstream capture and server limits; see TRUTH-003 ledger scenarios and TRUTH-005 cost-axis scenarios — UNPROVEN
- **TRUTH-001-KG-19** `docs/ARCHITECTURE.md:319` — “PARTIAL — boto3 response capture; streams are not consumed and unknowns remain unpriced. No admission gate.” — TRUTH-001-AS-01/009–012; upstream capture and server limits; see TRUTH-003 ledger scenarios and TRUTH-005 cost-axis scenarios — UNPROVEN
- **TRUTH-001-KG-20** `docs/ARCHITECTURE.md:320` — “PARTIAL — Sync/async generation and embedding capture; no streaming capture or pre-spend enforcement, with best-effort failure handling.” — TRUTH-001-AS-01/009–012; upstream capture and server limits; see TRUTH-003 ledger scenarios and TRUTH-005 cost-axis scenarios — UNPROVEN
- **TRUTH-001-KG-21** `docs/ARCHITECTURE.md:342` — “PARTIAL — Aggregate client linking, owned scopes, privacy, catalog/calibration/insight/work/status sync, taxonomy, commands and advisory/enforced policy retrieval. Server implementation is outside this tree. GPU sync precedes trust alarm; alarm blocks later ledger upload but unknown/error can continue. Unresolved org ownership uploads nothing.” — TRUTH-001-AS-01/009–012; upstream capture and server limits; see TRUTH-003 ledger scenarios and TRUTH-005 cost-axis scenarios — UNPROVEN
- **TRUTH-001-KG-22** `docs/ARCHITECTURE.md:395` — “Residency measurement and live warning are built. Exact historical context attribution, complete project-proportional receipt allocation, provider truth for every category and independently verified server behavior are not established by this tree.” — TRUTH-001-AS-01/009–012; upstream capture and server limits; see TRUTH-003 ledger scenarios and TRUTH-005 cost-axis scenarios — UNPROVEN

## Open Questions

None recorded.

## Traceability

Registry associations are descriptive, not proof of behavior: **C025** (`reconcile`), **C087** (`reconcile_ledger`), **C088** (`trust`), and **C128** (`saas audit`), in `src/spendguard/interface/capability_registry_data.jsonl:25`, `:87`, `:88`, `:128`. `reconcile all` dispatches to the unified report (`src/spendguard/interface/cli.py:496`); `reconcile-ledger` compares batch billing (`src/spendguard/analyze/reconciliation/ledger_sync.py:725`); `saas audit` invokes the completeness audit (`src/spendguard/egress/saas.py:1337`).

| Scenario | Existing end-to-end proving test | Partial evidence / contradiction |
|---|---|---|
| TRUTH-001-AS-01 | NONE — UNPROVEN | `tests/test_reconcile_e2e.py:69` derives LLM provider totals from the ledger; GPU truth is independently seeded at :94-99. `tests/test_batch_booking_collect_reconcile.py:47` exercises one stubbed Anthropic batch, not all three sources. |
| TRUTH-001-AS-02 | NONE — UNPROVEN | `tests/test_ledger_sync.py:150` audits stubbed provider data; `tests/test_ledger_sync.py:80` expects failed readers to return empty totals and zero pending, and `tests/test_ledger_sync.py:191` expects complete=true after a provider error, contradicting FR-003/004. |
| TRUTH-001-AS-03 | NONE — UNPROVEN | `tests/test_reconcile_e2e.py:114-120` tests `reconcile.run`, not trust; `tests/test_ledger_sync.py:117-121` suppresses leak output on errors. |
| TRUTH-001-AS-04 | NONE — UNPROVEN | `tests/test_reconcile_e2e.py:69` stubs the external bill and does not establish user-visible mechanism and confidence labels. |
| TRUTH-001-AS-05 | NONE — UNPROVEN | `tests/test_ledger_sync.py:242-279` includes independent attribution checks and a cross-classifier duplication regression; it does not prove this named CLI scenario. `tests/test_reconcile_e2e.py:69` derives the LLM bill. |
| TRUTH-001-AS-06 | NONE — UNPROVEN | No end-to-end successful omission audit identified. |
| TRUTH-001-AS-16–20 | NONE — UNPROVEN | Period-scoped batch completeness, standing gaps, boundaries, all-time and legacy result handling require independent proving tests. |

These classifications are evidence assessments, not claims that the cited tests were executed for this spec.

## Other Context

### Documents to correct

- `INTENT.md:54–56`: qualify the realtime promise as an estimate where provider billing evidence is unavailable; leave batch and remote-compute reconciliation to provider billing intact.
- `docs/AGENTIC.md:41–43`: permit estimated usage when a realtime provider returns none and require the estimated label.

### Metadata

**Spec ID:** TRUTH-001  
**Domain:** TRUTH  
**Status:** DRAFT  
**Promise:** provider-truth


### Summary

Reconcile the local ledger with provider billing where available across batch, realtime and remote compute, preserving the difference and making missing provider evidence visible; the realtime promise is an estimate. Provider evidence that is partial must never be presented as a complete fetch.


### Quick Guidelines

Provider billing is the magnitude to compare against recorded spend; attribution must not create more than provider truth. Distinguish independently observed billing from estimates and unknowns. Historical realtime is reconstructed from available conversation-token evidence without an admin key; estimates are not provider bills. Sources: INTENT.md:54–56; docs/AGENTIC.md:23–35; docs/ACCURACY.md:46–64.


### User Stories

- As a developer running a script, I need its recorded charges compared with provider evidence so I can find spend outside the gate.
- As an agent delegating work, I need incomplete reconciliation to remain visible so I do not rely on an unsupported complete total.
- As an account owner reading a receipt or close report, I need the actual bill and unexplained residual identified so I can understand what was captured.


### Edge Cases

- One provider fails after another succeeds; all providers fail; a provider returns an incomplete page or omits usage for a completed batch. Provider fetch failures remain partial; an unaccounted batch makes its placement period incomplete and is otherwise a standing named gap (FR-003).
- Realtime on another machine with no accessible conversation or billing evidence: report unknown; absence of an admin key alone is not sufficient.
- In-flight batch spend remains an estimate until billed and reconciled (docs/ACCURACY.md:68–69).


### Measurable Outcomes

- Each scenario is independently proved end to end or explicitly reported UNPROVEN; no percentage target is asserted without owner agreement (PROPOSED: creates an auditable completion criterion for this draft).
- Provider-fetch failures and missing batch pages result in no complete-coverage claim (owner-maintained reconcile skill, sections 1 and 1b; FR-003).


### Key Entities

- **Provider truth:** billing evidence supplied by a provider for the relevant source and period.
- **Captured/accounted spend:** spend recorded or attributed in the local ledger.
- **Residual:** provider truth not accounted for by recorded or attributed spend.
- **Completeness:** whether all provider evidence needed for the stated comparison was obtained; unknown evidence is not zero.


### Additional partial evidence

Additional partial evidence, not end-to-end proof: `tests/test_batch_booking_collect_reconcile.py:70` derives expected dollars using the same pricing function; `tests/test_realtime_reconstruction_surface.py:103` distinguishes estimates from missing evidence and :117 permits an estimated source to be complete. `tests/test_reconcile_core.py:70` retains older admin-only assumptions; `tests/test_trust.py:35`, `tests/test_reconcile_unpriced_not_zero.py:80`, and `tests/test_reconstruction_project_truth_guard.py:44` are partial coverage. No tests were executed for these assessments.

### Session fact capture during live writes

Session transcripts are append-only and can grow or disappear during capture. Each scan reads through the size recorded at its opening snapshot, retains that snapshot identity, and accepts growth on the same device and inode; the next capture revisits the changed file. A line cut by that snapshot is deferred, while a complete JSON final line without a newline remains eligible. Replacement or truncation is retried within the configured stability attempts. A vanished transcript is removed and counted as deleted; an unreadable or repeatedly unstable transcript is a named, counted gap, and the basis is published from the other files. An unreadable directory retains the existing unavailable-source behavior. Batch limits are resolved once per capture. The rebuildable cache stores compact message facts keyed by an integer file identity and position. This supports the owner’s 2026-12-15 12:45 retention, 13:02 working-behavior, and 15:06 efficiency decisions.
