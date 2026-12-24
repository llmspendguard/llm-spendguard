# Money target data model

What the money data of llm-spendguard should look like so that the 13 agreed money rules hold.
It names the entities, says how many of each relate to how many of the other, lists every column
of the main rows, gives the contract of the one cost function, and shows the plan price formulas
with algebraic close checks.

- Companion documents: `data-dictionary.md` (what exists today), `build-flow.md` (the
  order of work), `decisions.md` (decided 2026-12-23).
- Code is cited as `file:line` against this worktree. Paths are relative to `src/spendguard/`.
- Section 12 lists proposed names; pull request 24 verifies uniqueness before implementation.
- "Decision N" points to `decisions.md` and was decided 2026-12-23.
- "Dictionary P1-a" and the like point to a defect in `data-dictionary.md`.

## 1. The 13 rules, in short

1. List prices come from each provider's own page. Other public price lists are checks only. A
   difference over 10% raises an alarm.
2. Every row carries real dollars and estimated dollars. The two are never added together.
3. Real dollars are cost incurred: API usage charges, plan fees, remote compute and separately
   named credit expiry losses, including charges before payment. Cash paid is a separate dated
   figure (section 3); neither figure is added to estimated value.
4. A model has two prices. The metered price is the provider's API price at that time. The plan
   lane price is the applicable fee share divided by a separate estimated allocation-unit scale,
   with separate input and output prices; the provider's allowance is inferred with consumption
   weights. The allocation price is never zero for a positive-fee plan. Readings and prices are kept by day, week and month,
   with the time of day. A price that differs by hour is applied by the hour of the call.
   - 4A. Cached input has its own plan lane price.
   - 4B. Consumption weights describe allowance use and are fitted from aligned provider
     readings, initialized from dated, sourced provider publications. Separate allocation weights
     spread the plan fee over observed use. Capacity uses only consumption weights (decision 16).
   - 4C. At month end, the plan lane costs plus the unused part equal the fee.
   - 4D. A plan declared with a zero fee has no plan lane price, because there is no fee to
     divide (decision 14). Its calls record their tokens, and their use is shown only as value at
     API prices (rule 13), labelled free tier. No plan token price and no plan call amount is
     written for such a plan, never zero. The never-zero rule applies to every plan with a
     positive fee, and the fee identity of rule 4C is not computed for a zero-fee plan.
5. What each row shows, real side then estimated side. Metered call: the charge, the forecast.
   Plan call: covered by the fee row, tokens times plan lane prices. Paid overage: the charge, only
   the part the plan covered. Plan fee: the fee, the used and unused parts. Not billed yet:
   pending, the best estimate.
   - 5D. Projected overage is an estimate until a bill proves it.
   - Every usage row has exactly one kind: realtime metered, batch metered or subscription lane.
     Tokens are recorded whenever they are known. Unknown is stored as unknown, never as 0.
6. Whenever price evidence exists, there is a price labelled exact or estimated. A historical
   price without dated evidence is a proxy, not a floor unless a lower bound is proved.
7. An unknown price is estimated whenever evidence exists. A paid batch whose
   price is only estimated waits for an explicit OK.
   - 7E. Evidence, in order: our bills, our measured use, the provider's site, other public price
     lists, the closest model.
   - 7F. Caps check the high end.
   - 7G. With no sourced rate for a unit, mark `rate_not_known` and use decision 15's
     catalogue-wide median proxy for an estimated total when available. With no catalogue row
     for the unit kind, show the priced subtotal and count of unpriced units, with no total, and
     alert for a price. Admit the call with a warning
     even when a cap's exposure bound is unknown; only an evidenced cap exceedance refuses.
     An estimate-only paid batch waits for owner approval. Decision 15.
8. A past call uses the price of its time. If that is not known, the nearest later price is a
   labelled historical proxy unless dated evidence proves a lower bound.
   - 8H. Better evidence supersedes the proxy through an approved correction.
9. Asking for a cost requires: metered or plan lane, provider, model, date, tokens by type.
   - 9I. Also: batch or live, service tier, reasoning level, context length, region, plan, account. A missing one is
     an error.
10. One catalogue. A price is entered once, with a source, and is the same on every machine.
    - 10J. A negotiated rate is stored apart and labelled.
11. Provider sites count, not only one public price list.
    - 11K. Our bills decide what we paid. The provider's site decides list prices. A difference
      stays open until it is explained.
12. History is fixed only after the fix is explained and verified. Admin keys are used only for
    reconciliation and development data.
    - 12L. Every historical correction needs an explanation, a dry run, explicit owner approval,
      and a linked row that keeps the original, including corrections to open estimates.
13. Savings: what plan usage would have cost at API prices is a separate figure. It is never added
    to the others.

## 2. Derivation

1. **Structure.** Usage comes as events: one call attempt or one mined turn. Each has a count per
   unit (fresh input tokens, cached input tokens, output tokens and more; the set of units is
   open). A price depends on provider, model, kind of usage, variant, unit and instant. A plan has
   one fee per billing period and any number of limits. Each limit has windows. A reading gives
   the fraction used of one limit at one instant, never a count. Sizes at this release: 75
   catalogue models from 11 providers, 6 plan lanes, a reading about every half hour, windows from
   5 hours to a month.
2. **What that forces.** A price that depends on the instant must be a dated row found by the
   instant, so every cost request carries the instant. An open set of units must be rows, one per
   unit, not a fixed set of columns. One call counts against several limits at once, so a fee
   cannot be divided limit by limit: one selected capacity limit governs consumption, and
   independently evidenced pools of the plan each carry their stated fee share. Other limits only restrict. A
   reading has no count, so the allowance must be worked out from the usage we saw divided by the
   fraction that moved over the same evidenced span. A display-rounded fraction and unseen usage
   make an unmatched quotient only an estimate; an aligned interval with a proved upper fraction
   can establish a lower capacity bound. The fee is fixed, so its parts must be defined to add to
   it.
3. **Floor.** Per call: one price lookup, no model call, one usage row with its unit rows, one
   initial money row. Per plan and month: one allocated fee share and one close; one real fee
   charge per evidenced charge identity, which can fund several months. Per reading: one row.
4. **Why this design.** Dated price rows and one cost function follow from the first sentence of
   line 2. The usage row with unit rows follows from the open set of units. The capacity limit,
   evidence-based allowance and month-end split follow from the last four sentences. No
   approach was chosen first and fitted afterwards.
5. **Frame.** The design follows the 13 rules and these standing decisions: one settings file; one
   catalogue for models and prices; one function per concept; the same capability on the command
   line, the programming interface and the tool-server interface. Section 11 lists where the
   design frame is corrected.

## 3. Words used

- **Usage row.** What was used: one call attempt or mined turn, with its kind and its counts.
- **Money row.** Dollars: one row of `spend_events`.
- **Price row.** One dated price of one model from one provider.
- **Published plan.** A plan as a provider sells it. **Held plan.** A published plan the user pays
  for.
- **Plan month.** One billing period of a held plan, from one billing day to the next.
- **Limit.** One usage limit of a plan. **Window.** One stretch of time that a limit counts over.
- **Reading.** What a provider shows for one limit at one instant: the fraction used and the reset
  time.
- **Consumption weight.** How fast a unit on a model consumes provider allowance; it is fitted
  against aligned fraction-used readings. **Allocation weight.** How a unit shares the plan fee;
  it is kept separately and positive for priced use on a positive-fee plan. **Weighted unit.**
  Usage after the named weight, always marked consumption or allocation.
- **Real dollars / cost incurred.** The effective charge for usage or service, or a separately
  named loss on expiry of paid credit, at its incurred instant, whether settled or not. An exact
  metered computation can be incurred before billing; a plan fee requires charge evidence. A
  credit purchase is an asset transfer, not incurred cost.
  **Cash paid.** Net cash sent to a provider, dated to payment; a prepaid credit purchase adds
  cash on its purchase date and a refund reverses it on its refund date. Credit use and expiry do
  not add to cash paid. These are separate axes.
- **Allowance.** How many weighted units one window of a limit allows.
- **Capacity limit.** The selected limit used to infer allowance consumption; independent pools
  receive fee shares by evidenced comparable capacity, never by counting one fee per limit.
- **Label.** Exact or estimated; a proved lower bound may be labelled floor (rule 6).
- **API-price value.** What plan usage would have cost at the metered price (rule 13).
- **Plan call.** A call served by a plan. **Metered call.** A call billed per token.

## 4. Entities and where they live

| Entity | Table or key | Store | Status |
|---|---|---|---|
| Usage row | `call_usage`, `call_usage_quantity` | ledger database | new |
| List of units | `usage_unit_definition` | shipped catalogue | new |
| Money row | `spend_events` with added columns | ledger database | extended |
| Calculation component | `money_calculation_component` | ledger database | new |
| Evidence and source check | `money_evidence`, `price_source_check` | ledger database | new |
| Duplicate adjudication | `duplicate_group`, `duplicate_group_member` | ledger database | new |
| Billing and reporting calendar | `billing_calendar`, `reporting_calendar` | ledger database | new |
| Price row | `dated_price`, `dated_price_unit_rate` | catalogue (see below) | new |
| Time band | `price_time_band` | shipped catalogue | new |
| Published plan | `published_plan` | shipped catalogue | new |
| Plan limit | `published_plan_limit`, `plan_limit_model_scope` | shipped catalogue | new |
| Consumption weight | `plan_consumption_weight` | catalogue and account ledger (see below) | new |
| Fee-allocation weight | `plan_fee_allocation_weight` | account ledger | new |
| Weight accuracy | `plan_weight_accuracy` | ledger database | new |
| Credit lot and movement | `prepaid_credit_lot`, `prepaid_credit_movement` | ledger database | new |
| Payment/refund and charge settlement | `settlement_event`, `charge_settlement_allocation` | ledger database | new |
| Per-limit usage consumption | `call_usage_limit_consumption` | ledger database | new |
| Plan pool and beneficiary use | `plan_capacity_pool`, `plan_beneficiary_use` | ledger database | new |
| Waiting-cost schedule | `waiting_cost_schedule` | ledger database | new |
| Held plan | entries under `held_plans` | the one settings file | new key |
| Plan month | `plan_period` | ledger database | new |
| Reading | `plan_limit_reading` | ledger database | new |
| Allowance estimate | `plan_allotment_estimate` | ledger database | new |
| Close of a plan month | `plan_period_close` | ledger database | new |
| Hold on a batch | `batch_price_approval` | ledger database | new |
| Difference between price sources | `price_source_gap` | ledger database | new |
| Bill line and its match | `bill_line`, `bill_match` | ledger database | new |
| Savings | `savings` with added `saving_id` and `saving_kind` | ledger database | extended |
| Decision snapshot and candidate | `money_decision_snapshot`, `money_decision_candidate` | ledger database | new |
| Issued report | `money_report_manifest`, `money_report_contribution` | ledger database | new |
| Call record | `calls` | ledger database | unchanged |
| Catalogue model | `models` | shipped catalogue | unchanged |
| Money audit and calendar locks | `spend_audit`, `ledger_locks` | ledger database | unchanged |

The catalogue has a shipped layer and a local layer today (dictionary P1, P2). In the target:

- The shipped layer holds list prices, time bands, published plans, limits and published
  consumption starting weights. It is the same on every machine (rule 10).
- The local layer holds only what belongs to one machine or one account: negotiated rates, plan
  lane prices, fitted consumption and fee-allocation weights, and an estimated price for a model the shipped layer lacks. It can
  never replace a shipped list price (decision 7).
- A fee the user pays is in settings only. It is never shipped.

A table's store can change without changing its columns. The final choice of database files
follows the wider storage plan.

## 5. Relationships

The default is many to many. Each "one to many" says why.

| # | From | To | How many | Why |
|---|---|---|---|---|
| 1 | provider | model | many to many | A model can be sold by several providers. Price rows carry the pair. Today one provider per model (dictionary P1-a). |
| 2 | provider and model | price row | one to many | A price row names exactly one provider and one model in its key. A plan lane price row names no model: it prices a weighted unit for a whole plan. |
| 3 | price row | unit rate | one to many | A rate is a part of one price row. |
| 4 | time band | price row, weight row | one to many | A row has at most one band. A price with two bands is two rows. |
| 5 | provider | account | one to many | An account id has meaning only at the provider that issued it. |
| 6 | account | held plan | one to many | A subscription is billed to one account. |
| 7 | published plan | held plan | one to many | A held plan entry names one published plan. A change of tier ends the entry and starts a new one. |
| 8 | held plan | plan month | one to many | A plan month is a billing period of one held plan. |
| 9 | plan fee charge row | plan month | one to many | `plan_period.fee_money_row_id` links each funded month to one evidenced charge. A charge for a year covers twelve months. A month with no charge evidence has no fee row link. Settlement links to the charge separately. |
| 10 | published plan | limit | one to many | A limit is a term of one plan. The same wording on another tier is another row, because its allowance differs. |
| 11 | limit | model | many to many | `plan_limit_model_scope`. A limit can count some models only; a model can count against several limits. |
| 12 | usage row | limit | many to many | One plan call counts against every limit of its plan whose scope includes its model. Not stored: it follows from scope and time. |
| 13 | limit | reading | one to many | A reading reports one limit at one instant. |
| 14 | limit of a held plan | allowance estimate | one to many | Estimates are versions over time. |
| 15 | published plan, model | consumption and allocation weight rows | one to many each | Each weight row has one plan and model; the two weight kinds have separate versions and purposes. |
| 16 | lane | held plan | many to many | Over time a lane can run on a new plan, and one plan can serve more than one client tool. Today one lane per provider is asserted (`store/reference_data/lane_registry.py:116`). |
| 17 | call record | usage row | one to many | A usage row has zero or one call record: a mined turn has none. Whether one `calls` row can stand for several provider attempts: could not determine. |
| 18 | usage row | unit quantity | one to many | A quantity is a part of one usage row. |
| 19 | usage row | money row | one to many | Every usage row has at least one money row. Paid overage and corrections can add rows. A call-kind money row has exactly one usage row; fee and close rows have none. The link is `spend_events.usage_id` to `call_usage.usage_id`. |
| 20 | bill line | money row | many to many | `bill_match`. One bill line can cover many rows, and one row can be paid by two lines. |
| 21 | plan month | close | one to zero or one | A plan month is closed once. A later fix is a correction row, not a second close. |
| 22 | plan month | window | many to many | A window can cross the end of a plan month. Not stored: computed from reset times. |
| 23 | batch signature | hold | one to many | A hold can exist before submission, and an expired hold can be requested again. Each hold names zero or one submitted `batch_jobs` row; a batch job can have zero or many approval versions. |
| 24 | price row | price difference | one to many | Each check of a price against another source is its own row. |
| 25 | price row | calculation component | one to many | Each per-axis, per-unit component cites its selected price and rate versions. A money row has one or many components, and can cite plan and API prices on different axes. `spend_events.price_version_id` is a legacy summary pointer, not complete calculation lineage. |
| 26 | plan month | money row | one to many for call and close rows | A call or close money row names at most one plan month through `spend_events.plan_period_id`. A fee charge row names no single month: its funded months link back through `plan_period.fee_money_row_id`. |
| 27 | plan month | usage row | one to many | A plan call's usage row names its plan month through `call_usage.plan_period_id`; the field is empty on metered usage. A plan month collects many usage rows. |
| 28 | unit definition | unit quantity, unit rate | one to many each | A quantity or rate names one unit from `usage_unit_definition`. A unit appears on many quantity and rate rows. |
| 29 | allowance estimate | close | many to many through close manifests | A close cites one consumption-allotment version per account/limit/pool and one allocation-price version per pool in its manifests. A version can close many plan months. |
| 30 | authoritative input | audit transition | one to many | Every new quantity, price, weight, reading, setting, match, attribution and money state has an append-only version or audited transition, including direct writes. Legacy deletions remain visible in `spend_audit`; new deletions are retired by pull request 22. |
| 31 | savings row | decision and attempts | many to one and one to many | A saving names its decision, selected baseline and actual attempts, and links later settlement or correction. The same decision can have several saving versions but one effective net amount per kind. |
| 32 | calendar lock row | other table | no stored reference | `ledger_locks` is keyed by accounting period; it is not a plan-month close. |
| 33 | credit lot | credit movement | one to many | Purchase establishes the cash-paid lot; use, refund and expiry conserve its balance without a second cash purchase. |
| 34 | plan pool | beneficiary use | one to many | Independent pools receive evidenced capacity shares; measured use assigns each pool's used fee to its beneficiaries and leaves unused fee unassigned. |

### Usage and money write invariant

`call_usage` holds request and response facts and its stable `usage_id`. The money ledger holds
`spend_events.usage_id`, a foreign key to it. Usage-to-money selects all `spend_events` rows by
`usage_id`; money-to-usage follows that foreign key. A money row of `metered_call`, `plan_call` or
`overage_charge` kind must have it. Fee and close rows do not. A correction keeps the same
`usage_id` and names its original money row through the existing correction link.

The database itself enforces both directions, so a direct insert outside the write function
fails instead of committing:

- A check constraint on `spend_events` requires `usage_id` to be present on every row whose
  `entry_kind` is `metered_call`, `plan_call` or `overage_charge`, and requires it to be empty on
  fee, close, remote-compute and other non-call rows.
- A foreign key from `spend_events.usage_id` to `call_usage.usage_id` blocks a money row that
  names no usage row.
- `call_usage.initial_money_row_id` is a required foreign key to `spend_events.id`. Both foreign
  keys are declared deferred, so the usage row and its first money row can be inserted in either
  order inside one transaction; the commit fails if either side is missing. A trigger checks that
  the named money row points back to the usage row and is of a call kind.

A direct insert of a `plan_call` money row with no usage ID violates the check constraint. A
direct insert of a usage row with no money row violates the required foreign key at commit.

The single `record_usage_with_money` write inserts the usage row, quantities and initial money
row in one database transaction, then commits only after verifying the money row exists. All
direct writers, miners, batch imports and retry-spool replays use this write; a failure rolls
the transaction back. The foreign keys and the check constraint back the write, and
reconciliation checks the invariant again for legacy and imported data.

A recording failure is never swallowed. A failed write raises, or the whole payload goes to the
failed-write spool (dictionary M3) and is replayed through the same write before the served
result is returned. If retries exhaust, the caller receives a loud named recording failure;
served text is not returned as a silent success. Today the plan-lane writer drops a recording
failure and returns the served text (`adapters.py:2142-2143`). Pull request 3 closes that, and
its gate tests both halves: the rollback of a failed money insert, and that a served call whose
first recording attempt fails is recorded from the spool before success or ends in a loud failure.
Every usage row therefore has money before billing. When the exact price is missing, that row
holds the best estimated amount, range, label and evidence method, with real state `pending` for
a metered charge or `covered_by_plan_fee` for a plan call. When quantity is unknown, the money
row still exists: its estimated side says `quantity_not_known`, carries the available bound and
evidence method, and never substitutes zero. Estimated overage uses an `overage_charge` row
with real state `pending` until a bill line proves the charge.

### Tick and tie

Reconciliation reads all usage and call-kind money rows, including reversed and corrected rows.
It recomputes expected real, estimated and API-price-value amounts from each usage row's unit
quantities, linked price versions and recorded correction lineage. It compares those expected
amounts with the net money ledger amounts in integer nano-dollars. A quantity not yet known is
compared by its named state and bound, never excluded or counted as zero.

| Check | Exact comparison | Report |
|---|---|---|
| Missing money | Every `call_usage.usage_id` has at least one call-kind `spend_events` row. | Usage id, call id, provider, instant, kind, source and missing-money count. |
| Missing usage | Every call-kind money row has a resolvable `usage_id`. | Money id, usage id, provider, instant, kind and orphan-money count. |
| Per call | For each usage id and, when present, each call id, recomputed usage-side real, estimated and API-price-value sums equal linked money-side net sums; states agree. | Both vectors, signed nano-dollar differences, quantity-state differences and linked row ids. |
| Per day | Group both sides by the usage occurrence day in the reporting zone and compare each amount axis and state count. | Day, both vectors, signed differences and affected usage ids. |
| Per plan month | Group by `plan_period_id`; compare call-kind amounts and states, then separately verify the close identity and fee allocation. | Plan period id, both vectors, signed differences, identity residual and affected ids. |
| Per provider | Group by provider, with each amount axis and state count kept separate. | Provider, both vectors, signed differences and affected ids. |

The report gives matched and unmatched row counts and a pass or fail for each scope. It never
combines real dollars with estimates or savings. An unexplained difference is a failure, never
a rounding note. Known corrections and pending quantities remain explicit states until resolved.
It also checks that the versioned billing and reporting calendars assign each usage instant and
posting instant to exactly one half-open UTC period. A locked month keeps its original issued
membership; later arrivals appear as linked corrections with their original usage date and a
new posting date.

## 6. Columns

Money columns are decimal text. Each has a whole-number copy in nano-dollars with the suffix
`_nano`, as the ledger does today (`store/reference_data/money_scale.py:20`). Instants are whole
numbers of milliseconds in UTC with the suffix `_utc_ms`.

### 6.1 Usage row: `call_usage`

Grain: one provider request or one mined turn. Each request in a batch has its own usage row and
provider request identity, even when several requests share a price. A usage row never mixes two
prices.

| Column | Type | Meaning |
|---|---|---|
| `usage_id` | whole number, key | |
| `usage_kind` | text, required | `realtime_metered`, `batch_metered` or `subscription_lane`. The table rejects any other value (rule 5). |
| `usage_source` | text, required | Who saw the usage: `gate` (spendguard made the call), `transcript` (read from a provider tool's session files), `provider_report` (read from a provider's usage report). |
| `usage_dedup_key` | text, required, unique | The provider and its request or message id when available; otherwise a source-local stable identity. Equal provider ids merge mechanically. Different keys are not proof of different calls. |
| `provider_request_id` | text | The provider's request or message id when present. |
| `attempt_id`, `root_attempt_id`, `retry_of_attempt_id` | text | One identity per provider attempt, including a charged timeout, retry, refusal and each batch request. The root and retry links retain the chain. |
| `attempted_at_utc_ms`, `served_at_utc_ms` | whole numbers | Keep when the request began and when service completed; a failed or refused attempt may have no served instant. |
| `charge_outcome` | text | `charged`, `not_charged` or `charge_unknown`; a timeout remains visible even when the provider charge is not known. |
| `duplicate_group_id` | whole number | The complete candidate group, including groups without a preferred provider-ID row. |
| `usage_identity_state` | text, required | `resolved`, `possible_duplicate` or `superseded`. A `possible_duplicate` row is kept but held out of every total and receipt until adjudicated; its open state fails reconciled coverage. |
| `possible_duplicate_of_usage_id` | whole number | A provisionally preferred row when evidence establishes one; empty when none is established. Group totals do not depend on this field. |
| `initial_money_row_id` | whole number, required, foreign key | The first money row of this usage row. Enforces the usage-to-money direction at commit (section 5). |
| `occurred_at_utc_ms` | whole number | The evidenced occurrence instant when precise; empty when only a bounded interval is known. It never invents service for an unserved attempt. |
| `occurrence_basis`, `occurrence_start_utc_ms`, `occurrence_end_utc_ms`, `occurrence_precision` | text, whole numbers | `served`, `attempted`, `provider_report` or `not_served`, with the evidenced bounded interval and precision. A served attempt uses service time when known; an unserved refusal uses attempt time for audit only and has no served instant or priced usage. An unknown-service timeout retains its bounded attempted/report interval and cannot be exact until resolved. |
| `provider` | text, required | The provider that served. |
| `model` | text, required | The model that served. |
| `requested_model` | text | The model asked for, when it differs. |
| `account_key` | text, required | The paying account, or `not_known`. |
| `held_plan_key` | text | Required for a plan call, empty otherwise. `not_known` when the lane's plan is not declared. |
| `plan_period_id` | whole number | The plan month of a plan call. |
| `executor` | text | The lane or client that ran it. Same meaning as `calls.executor`. |
| `service_tier` | text, required | The provider's tier or speed option, or `not_known`. |
| `reasoning_level` | text, required | The requested or reported reasoning level, or `not_known`; recorded on every usage row, independent of the token counts. |
| `context_length_tokens` | whole number | The input size that decides the provider's context price band. Empty means not known. |
| `region` | text, required | The provider's region or residency class, or `not_known`. |
| `grouped_request_count` | whole number, required | Always 1. Retained as an explicit assertion that a batch row never groups requests. |
| `call_id` | text | The `calls.id` value, when there is one. |
| `recorded_at_utc_ms` | whole number | When the row was written. |

Capture checks possible matches across source-local keys before a second row commits. A
`duplicate_group` keeps all member ids, evidence references, a preferred row only if established,
the agentic adjudication and its version. An unresolved group contributes an evidenced minimum
once to a provisional total, with its held-out count and an excluded-amount range displayed
beside that total. No individual row is silently preferred. An unbounded end is named.
Two $40 attempts whose identity is unresolved give a provisional $40 and a displayed $40 to $80
range, never an unqualified $40 or $80. Capture fails reconciled coverage until adjudication.
If evidence establishes one attempt, superseded money versions receive linked reversals; every
usage link remains traceable. If evidence establishes distinct attempts, both are released into
the effective total. This decision uses complete capture evidence, not timestamp or quantity
equality. A `possible_duplicate` row is never summed independently in a total or receipt.

### 6.2 Unit quantity: `call_usage_quantity`

| Column | Type | Meaning |
|---|---|---|
| `usage_id` | whole number | The usage row. |
| `usage_unit` | text | A unit from `usage_unit_definition`. |
| `quantity` | whole number or empty | Empty means not known. Never 0 as a stand-in (rule 5). |
| `quantity_basis` | text | `reported` by the provider, `estimated` by spendguard, or `not_known`. |
| `published_not_counted` | text | `yes` when the provider publishes this token type as not counted against the plan, `no` otherwise; empty on metered rows. This is source evidence, not a forced numeric weight (decision 16). |
| `covered_quantity`, `billable_overage_quantity`, `coverage_unknown_quantity` | whole numbers or empty | An evidenced per-unit split. When resolved, the first two sum to `quantity`; otherwise the unresolved part is explicit and all known parts sum to `quantity`. Never infer coverage from a fee row. |
| `coverage_state_at_admission`, `coverage_evidence_id`, `overage_tariff_version_id` | text or keys | The admission-time limit state, provider signal and applicable overage tariff, preserved for later bill settlement. |
| `allocation_weight_version_id`, `applied_allocation_weight` | key, decimal | The dated fee-allocation weight applied to the covered part of this unit; empty on metered rows. Consumption weights applied to each limit live in `call_usage_limit_consumption`. |

Key: `usage_id` with `usage_unit`. Units never overlap: each token is counted in exactly one unit.
The token units are `input_fresh_token`, `input_cached_token`, `cache_write_token`, `output_token`
(visible output, without reasoning) and `reasoning_token`. Other units are counted things a
provider prices or weighs, for example a tool call, a search call, an image or a prompt. Where a
provider prices cache lifetimes apart, each lifetime is its own unit.

This removes two defects. Fresh, cached and cache-write input no longer share one number
(dictionary C1-c). Unknown no longer becomes 0 (dictionary C1-b, M1-c).

### 6.3 Money row: `spend_events`

Every existing column stays (dictionary M1). These columns are added.

| Column | Type | Meaning |
|---|---|---|
| `entry_kind` | text | `metered_call`, `plan_call`, `overage_charge`, `plan_fee_charge`, `credit_expiry_loss`, `plan_true_up`, `uncaptured_plan_usage`, `plan_fee_unused`, `plan_fee_remainder`, and the existing kinds for remote compute and external charges. Credit purchase and refund are cash movements, not incurred-cost rows. |
| `real_amount_usd` | money | Cost incurred. Present only when the state is `billed` or `computed`. |
| `real_amount_state` | text | `billed`: proved by an invoice line or recorded charge/payment. `computed`: an exact price times reported usage, not yet matched to a bill (decision 2). `pending`: cost is expected and the amount is not known yet. `covered_by_plan_fee`: no amount, the plan's evidenced fee charge row carries it. `not_real_money`: the row is an estimate only. |
| `incurred_at_utc_ms` | whole number | Recognition instant for cost incurred: usage/service charge date or evidenced charge date. A payment-only fee source uses its evidence date once, labelled as such. |
| `cash_paid_usd`, `cash_paid_at_utc_ms` | money, whole number | Legacy settlement projection only; new cash totals use immutable `settlement_event` and `charge_settlement_allocation` rows, permitting multiple dates per charge. Never added to `real_amount_usd`. |
| `estimated_amount_usd` | money | Estimated dollars. |
| `estimated_amount_state` | text | `priced`: a complete amount is present. `rate_not_known`: one or more units have no sourced rate; a catalogue-wide proxy may supply an estimated total, otherwise only a priced subtotal and unpriced-unit count are shown. `quantity_not_known`: a unit has no count. `free_tier`: no plan lane price or call amount applies. `forecast_not_made` and `apportioned_to_plan_months` name other absent-amount cases. None writes zero as a substitute. |
| `estimate_label` | text | The selected price evidence label, `exact` or `estimated`; `floor` only with a proved lower bound. An estimated selected row never yields an exact money label. |
| `estimate_low_usd`, `estimate_high_usd` | money | The range of the estimate. |
| `estimate_method` | text | How the estimate was made (section 7). |
| `price_version_id` | whole number | The selected price row, if one was used. A catalogue-wide proxy names all source rows in the calculation manifest. |
| `calculation_version_id` | whole number | The immutable component manifest for every real, estimated and API-price-value axis. The single `price_version_id` does not replace the manifest. |
| `coverage_state`, `coverage_evidence_id` | text, key | Covered, billable or unresolved split linked to per-unit quantities and the admission snapshot. |
| `usage_id` | whole number, foreign key | References `call_usage.usage_id`. Required for every call-kind money row; empty on fee, close, remote-compute and other non-call rows. |
| `held_plan_key`, `plan_period_id` | text, whole number | The plan and the plan month, on plan rows. |
| `api_price_value_usd` | money | On a plan call: what the same usage would have cost at the metered price at that instant (rule 13). |
| `api_price_value_label` | text | The label of that figure. |
| `payment_evidence_id` | text | Legacy name for the canonical fee charge identity resolved from invoice-line or recorded-payment evidence. Unique among fee rows; payment evidence may arrive later. |

Rules for the money row:

- Each side holds an amount or a named state. A side is never empty without a reason, and never 0
  as a stand-in.
- No reader adds `real_amount_usd` to `estimated_amount_usd`, or either to `api_price_value_usd`
  (rules 2 and 13).
- The authoritative cash projection sums each immutable payment or refund `settlement_event` once
  at its own date; `charge_settlement_allocation` assigns it to charge identities without
  creating another cash or incurred row. Credit use contributes only to incurred cost and credit
  expiry only to its named incurred loss. A $100 invoice paid $60 then $40 has one $100 incurred
  charge and two cash dates; a second $100 incurred row or one collapsed cash date fails.
- `calls.cost` stays what it is: real metered dollars. Caps per intent sum it
  (`store/call_corpus/calls.py:985-1008`), so an estimated plan cost must never be written there.
- The older column `est_chat_usd` holds the API-price value today (dictionary M1-b). Old rows keep
  it and are not rewritten. New rows carry that figure in `api_price_value_usd`.

One authoritative, row-version-aware projection reads old and new rows. A new row takes the new
axis fields, while an old row interprets legacy real, estimated and `est_chat_usd` by its recorded
legacy kind. It applies linked corrections once and excludes adjudicated duplicates once. Every
reader, rollup and server push uses this projection; the two representations of one new charge
are never added. A legacy $10 `est_chat_usd` value remains a $10 API-price value. A $10 charge
written to both old and new columns projects as $10, never $20.

`money_calculation_component` is immutable per money row, axis and usage unit. It stores the
reported or estimated quantity and basis, occurrence-time precision, selected rate and label,
applicable consumption or allocation weight and version, source evidence id, rounding rule and
version, and exact integer nano-dollar
contribution. A component for plan cost and one for API-price value may use different price
versions. The sum of effective components reproduces each axis of the projected money row.

### 6.4 Price row: `dated_price`

| Column | Type | Meaning |
|---|---|---|
| `price_version_id` | whole number, key | |
| `price_kind` | text | `metered_list`: a provider's list price. `negotiated`: a rate agreed for one account (rule 10J). `plan_lane_derived`: worked out for one held plan. |
| `provider` | text, required | |
| `model` | text | Required, except on `plan_lane_derived` rows. |
| `usage_kind` | text | The kind of usage the row prices: `realtime_metered`, `batch_metered` or `subscription_lane`. |
| `service_tier` | text | The tier the row applies to, or `any`. A provider's speed option is a tier. |
| `context_min_tokens`, `context_max_tokens` | whole numbers | The context band the row applies to. Empty means no bound. |
| `region` | text | A region, or `any`. |
| `time_band_id` | whole number | Empty means all hours. |
| `effective_from_utc_ms` | whole number, required | The first instant the price applies. |
| `effective_until_utc_ms` | whole number | Empty means still in force. |
| `price_label` | text | `exact`: taken from the stated source. `estimated`: made under rule 7. A `metered_list` row is labelled exact only when its source is the provider's own pricing page (rule 1); a price taken from any other public list is never exact. |
| `price_method` | text | For an estimate, the evidence used in rule 7E order, or `no_direct_evidence` for a sourced policy proxy. For a plan lane price: the sourced allocation-scale method and allocation-weight version, with the separate consumption-allowance method recorded on its own estimate row. An API comparison is not an allotment method. |
| `price_source_url` | text | Where the price was read. On a `metered_list` row labelled exact: the provider's own page. |
| `source_read_on` | date | When this immutable price version's source was read. A reread is a new source-check observation, not an edit. |
| `source_confirmed_on` | date | Confirmation at creation of this immutable version, if any. Later rereads append `price_source_check` rows and never change this date. |
| `entered_by` | text | The release, command or job that wrote the row. |
| `account_key` | text | On `negotiated` rows. |
| `held_plan_key`, `plan_period_id`, `plan_limit_key`, `pool_key`, `allotment_estimate_id` | text, whole numbers | On `plan_lane_derived` rows; limit and pool select the independent fee share and allocation scale. |
| `supersedes_price_version_id` | whole number | The row this one replaces. Rows are never edited. |
| `recorded_at_utc_ms` | whole number | When the row was written. |

Two rows with the same key (kind, provider, model, usage kind, tier, context band, region, time
band, account or plan/limit/pool) must not overlap in time, unless one supersedes the other.

`price_source_check` appends each reread with observed date, evidence id, result and confirming
person. A changed price creates a new dated row. The old row and its source date never change.

List-price provenance is measured per shipped model: a price counts as provider-sourced only
when its row names the provider's own page. A check against any other public price list is
recorded in `price_source_gap` and never counts toward that coverage (rule 1). The build-flow
gate for list prices tests this coverage, not the number of sources compared.

### 6.5 Unit rate: `dated_price_unit_rate`

| Column | Type | Meaning |
|---|---|---|
| `price_version_id` | whole number | The price row. |
| `usage_unit` | text | A unit from the unit list. On a plan lane row: the single unit `allocation_weighted_unit`. |
| `usd_per_million` | decimal text | Dollars per 1,000,000 units. |
| `rate_basis` | text | `listed`: the source states it. `derived`: worked out from another rate by a stated fraction. |

### 6.6 Time band: `price_time_band`

| Column | Type | Meaning |
|---|---|---|
| `time_band_id` | whole number, key | |
| `provider` | text | |
| `band_name` | text | For example peak or off-peak. |
| `band_time_zone` | text | The zone the provider states, as a zone name. |
| `weekdays` | text | The days the band covers. |
| `start_minute_of_day`, `end_minute_of_day` | whole numbers | In that zone. |
| `effective_from_utc_ms`, `effective_until_utc_ms` | whole numbers | When the band rule applies. |
| `price_source_url`, `source_read_on` | text, date | Where and when it was read. |

`billing_calendar` versions the account's billing zone, renewal rule and the half-open UTC
intervals obtained from local billing dates. `reporting_calendar` versions the zone and period
rules used for reports. A call has a usage instant; a bill or credit has a posting instant. Both
dates are kept. Membership uses `[start_utc_ms, end_utc_ms)`, so each instant belongs to exactly
one period, including at daylight-saving changes and renewal boundaries. A late arrival into a
locked period keeps its usage date and posts a linked correction in the open period after
decision 12 approval; the issued
locked report remains reproducible.

A band is chosen by turning the call's instant into the band's zone and comparing day and minute.

### 6.7 Plan: `published_plan` and the held plan

`published_plan` (shipped):

| Column | Type | Meaning |
|---|---|---|
| `published_plan_key` | text, part of the key | The stable identity of the plan as sold. The full key of a row is this with `effective_from_utc_ms`. |
| `provider` | text | |
| `plan_name` | text | The provider's name for the tier. |
| `list_fee_usd` | money | The published fee for one month on the monthly term. |
| `overage_rule` | text | What the provider does past a limit: `extra_usage_at_api_rates`, `credit_packs`, `prepaid` or `wait`. |
| `shares_pool_with` | text | Other products of the provider that draw on the same limits. |
| `effective_from_utc_ms`, `effective_until_utc_ms` | whole numbers | A change of name, fee or terms is a new row under the same key with a later `effective_from_utc_ms`. Rows are never edited, so history is kept and held plans keep naming the one key. The version in force at an instant is the latest row whose range covers it. |
| `price_source_url`, `source_read_on` | text, date | Where and when it was read. |
| `source_confirmed_on` | date | Confirmation when this immutable fact version was created, if any. A later reread appends evidence; a changed fact creates a new version. Empty means not confirmed. A price that depends on an unconfirmed fact is labelled estimated. |

Prepaid credit lots record the purchase as cash paid on the purchase date, then record each use at
its allocated **paid basis** in cost incurred; the provider's face-priced usage remains a separate
comparison. Buying $100 face for $80 and consuming all records $80 incurred and $80 cash, with
the $20 discount recorded once as face less paid basis, not a second expense or saving. Credits
included in a subscription have zero additional paid basis: their use draws from the one incurred
plan fee and adds no second incurred charge. A refund of unused balance is negative cash paid on its refund
date; expiry is a separately named incurred loss on its expiry date. For each lot, purchased
face value equals used, refunded, expired and remaining face value; allocate paid basis by the
provider's stated conversion rule, or proportionally to face when none is stated, with any
discount or currency difference explicit. Using $50 of a $100-face lot bought for $80 incurs
$40 and leaves $40 paid basis; charging $50 usage or booking the $20 discount twice fails.
Neither use nor expiry is a second cash payment (decisions 17 and 18).

Held plan (one entry under `held_plans` in the settings file):

| Key | Meaning |
|---|---|
| `held_plan_key` | The user's short name for this entry. |
| `published_plan_key` | The published plan it is. |
| `account_key`, `account_label` | The account that pays. A label, never a credential. |
| `billing_term` | `monthly`, `quarterly` or `yearly`. |
| `fee_usd` | What the user pays per term. |
| `first_period_start` | The first billing day. Later plan months follow from it. |
| `ended_on` | Optional end date. |
| `lanes_served` | The lanes that run on this plan. |
| `beneficiaries` | The people or organisations eligible to use this plan, named by configured keys. |
| `capacity_pools` | Independent pool keys and their evidenced limits and model scope; unresolved pool structure is explicit. |

### 6.8 Plan month: `plan_period`

| Column | Type | Meaning |
|---|---|---|
| `plan_period_id` | whole number, key | |
| `held_plan_key` | text | |
| `published_plan_key` | text | The published plan; the version is the row in force at `period_start_utc_ms`. |
| `period_start_utc_ms`, `period_end_utc_ms` | whole numbers | The versioned billing calendar's half-open UTC interval, from one local billing renewal to the next. |
| `billing_calendar_version_id`, `reporting_calendar_version_id` | whole numbers | Calendar rules used to derive billing membership and reporting dates. |
| `plan_fee_usd` | money | The evidenced fee allocated to this month in whole nano-dollars. Before evidence, the declared expected share, labelled estimated. The last month of a multi-month payment takes the division remainder. |
| `fee_source` | text | `expected` from settings, `invoice_line` or `recorded_payment`. Only the latter two support incurred fee cost. |
| `fee_money_row_id` | whole number | The evidenced `plan_fee_charge` row's `spend_events.id`; empty while the fee is only expected. |
| `period_state` | text | `open`, `closing` (ended, waiting for a window to end) or `closed`. |
| `recorded_at_utc_ms` | whole number | When the row was written. |

Only a declared held plan opens a `plan_period`. Opening a plan month posts no incurred charge: a
plan month accounts for a share of a charge, it never is one. A real `plan_fee_charge` row is
written only for a charge supported by an imported invoice line or recorded payment — exactly
one row per charge identity (section 8.4). On a
monthly term one payment covers one plan month. On a longer term one payment covers several
plan months; the later months carry only their estimated-side allocation
  (`apportioned_to_plan_months`), never a second incurred charge. Before charge evidence, the month
  carries only an expected fee on the estimated side. An undeclared lane's
usage still has a linked money row with a labelled estimate and `held_plan_key = not_known`;
its `plan_period_id` is empty until a held plan is declared and evidence supports allocation.
For a shared plan, divide its fee across independent pools in proportion to evidenced
consumption-weighted capacity for the same period. Within each pool, the evidenced used fraction
of its fee is assigned to beneficiaries in proportion to their measured allocation-weighted
usage; the unused fraction stays unassigned and is shown as unused. Uncaptured usage and unknown
pool capacity remain unresolved rather than assigned to a beneficiary. Pool shares, assigned
use, unresolved and unused must conserve the one fee. The live pool boundaries and comparable
capacities remain undetermined (decision 19).

### 6.9 Plan limit: `published_plan_limit`, its scope, and weights

`published_plan_limit` (shipped). A plan has any number of these.

| Column | Type | Meaning |
|---|---|---|
| `plan_limit_key` | text, part of the key | The stable identity of the limit. The full key of a row is this with `effective_from_utc_ms`. |
| `published_plan_key` | text | |
| `plan_limit_window_kind` | text | `fixed_reset` (resets at fixed times), `from_subscription` (counted from the subscription's start), `first_use` (starts at the first request and runs its length), `rolling` (always the last stretch of its length). |
| `window_seconds` | whole number | The window's length. |
| `allowance_unit_name` | text | What the provider counts, for example credits, weighted tokens or prompts; or `not_stated`. |
| `published_allowance` | decimal | The number per window in that unit. Empty when the provider publishes none. |
| `relative_multiple`, `relative_to_plan_key` | decimal, text | When the provider only says "N times" another plan. |
| `reader_bucket_label` | text | The provider's displayed label after an evidence-backed, agentic mapping to this limit. The stored label is matched exactly on later readings; ambiguous or changed labels remain unmatched until adjudicated (dictionary F3-a). |
| `reported_resolution` | decimal | The step of the provider's display, for example 0.01 for whole percents. |
| `effective_from_utc_ms`, `effective_until_utc_ms` | whole numbers | A promotion with dates is its own row under the same `plan_limit_key`, with its own `effective_from_utc_ms`. It is added without replacing history and without changing the identity that held plans, readings and estimates name. |
| `price_source_url`, `source_read_on`, `source_confirmed_on` | text, dates | As for `published_plan`. |

Everywhere a plan or limit key is stored — held plan entries, plan months, readings, allowance
estimates and weights — it names the stable key. The version is resolved by the instant of the
referencing row. A model-scope row itself is versioned because a promotion can change scope.

`plan_limit_model_scope`: `plan_limit_key`, `limit_effective_from_utc_ms`, `model`. No rows for a
particular limit version means that version counts every model. The scope row references the
composite key of `published_plan_limit`; older scope versions remain queryable.

`plan_consumption_weight` and `plan_fee_allocation_weight` have separate versioned rows:

| Column | Type | Meaning |
|---|---|---|
| `published_plan_key`, `account_key`, `plan_limit_key`, `pool_key`, `model`, `usage_unit` | text | What the weight is for. Consumption rows require account, limit and pool scope; allocation rows require account and pool scope and use an explicit `not_applicable` limit sentinel. Published defaults are copied into scoped held-plan versions before use. |
| `service_tier` | text | A tier, or `any`. |
| `context_min_tokens`, `context_max_tokens` | whole numbers | The context band; the unique key uses explicit `any` sentinels for absent bounds. |
| `time_band_id` | whole number | The time band, or an explicit `any` sentinel in the unique key for all hours. |
| `weight_per_unit` | decimal | Consumption-weighted or allocation-weighted units per reported unit, according to the table. |
| `weight_method` | text | Consumption: `published_initial` or `fitted_readings`; allocation: `declared_allocation` or `calibrated_allocation`. Never substitute an API-price ratio for provider allowance evidence. |
| `published_not_counted` | text | On consumption rows, the provider's dated and sourced statement. It does not force the fitted numeric weight. |
| `reasoning_level` | text | An allocation dimension. Consumption rows use an explicit `any` sentinel unless aligned readings show a separate reasoning dimension improves prediction beyond model and token-kind counts. |
| effective and source columns | | As for `published_plan_limit`. |

Fit consumption weights to movement between provider fraction-used readings over many complete,
aligned intervals. The design matrix contains token counts by model and kind (fresh input,
cached input, output, reasoning); the observed response is fraction movement. Usage and both
readings must cover the same window span, with reset and unobserved-tail intervals excluded from
the fit. Resolve scale against a published allowance or an evidenced capacity anchor; otherwise
retain relative weights and an estimated scale. Start from provider-published counting facts,
dated and sourced as prices (dictionary section 4); publish fit method, interval set and error.
Provider-not-counted units can fit near zero, but are not set to zero by assumption. Record
predicted versus displayed usage per plan and week as `plan_weight_accuracy`; failure of the
declared accuracy gate blocks a measured claim. With no provider reading, retain only labelled
estimates supported by dated published values; if they provide no numeric basis, mark the numeric
weight unresolved. Capacity inference uses only consumption weights.

### 6.10 Reading: `plan_limit_reading`

| Column | Type | Meaning |
|---|---|---|
| `plan_limit_reading_id` | whole number, key | |
| `held_plan_key` | text | |
| `plan_limit_key` | text | Empty when the label matches no published limit. |
| `reader_bucket_label` | text | The label as the provider showed it. |
| `read_at_utc_ms` | whole number | When the reading was taken. |
| `reading_state` | text | `known`, `no_data` (the reader ran and got nothing) or `no_reader` (this lane has no reader). |
| `fraction_used_reported` | decimal | From 0 to 1, as shown. Present only when the state is `known`. |
| `reported_resolution` | decimal | The step of the display at this reading. |
| `window_resets_at` | instant | The reset time shown. Empty when none is shown. |
| `reading_source` | text | The reader that produced it. |
| `evidence_id` | whole number | The immutable retained provider response and displayed fraction used. |
| `recorded_at_utc_ms` | whole number | When the row was written. |

Every reading is kept. Rule 4 asks for readings by day, week and month with the time of day.
Readings are stored by instant, so each of these can be read out.

### 6.11 Supporting rows

- `call_usage_limit_consumption`: `usage_id`, `usage_unit`, `account_key`, `plan_limit_key`, `pool_key`, applied consumption weight and version, counted quantity and weighted units. One usage unit has a separate row for each applicable limit; an evidenced excluded limit has zero counted units without zeroing another limit. For example, 10 units can consume 10 weekly units and 0 five-hour units. A single shared consumption value fails.
- `plan_allotment_estimate`: `allotment_estimate_id`, `held_plan_key`, `account_key`, `plan_limit_key`, `pool_key`,
  `allotment_version`, `allowance_units` (estimated weighted units per evidenced interval),
  `allocation_scale_units` (separate positive fee-allocation denominator),
  `allocation_scale_method`, `allocation_weight_version_id`, `allotment_method`
  (`published_allowance`, `measured_interval`, `closest_plan`, `configured_initial`),
  interval start/end, observed fraction bounds, used units, unobserved-tail state, evidence ids,
  alternative consumption allowances and independent allocation-scale alternatives or a named `no_bound` state for each, routing sensitivity, `is_capacity_limit`,
  `effective_from_utc_ms`, `recorded_at_utc_ms`. API prices never change either scale.
- `plan_weight_accuracy`: `held_plan_key`, plan week, reading and usage interval ids, weight
  version ids, observed fraction movement, predicted fraction movement, absolute and relative
  error, configured gate version and pass state. Report every plan/week with readings; a missing
  comparable interval is `unresolved`, never an accurate zero. No-reader plans retain sourced
  published-value estimates only where a numeric basis exists, otherwise an unresolved numeric
  weight, and an explicit `no_reader` accuracy state.
- `prepaid_credit_lot`: provider, account, purchase identity, face value, paid basis, currency,
  purchase cash amount and date, remaining face and basis. `prepaid_credit_movement`: lot,
  movement kind (`use`, `refund`, `expiry`), face and basis, usage or refund evidence, incurred
  and cash dates as applicable. Lot conservation is checked in face and paid-basis units.
- `settlement_event`: immutable provider/account/source payment or refund identity, signed cash amount, currency, settlement instant and evidence id; a prepaid purchase or refund names its credit lot. `charge_settlement_allocation`: charge-settlement event id, charge correction-chain id and signed allocated amount. Charge allocations sum to each charge-settlement event without exceeding its cash amount, and a charge's settled share never exceeds its effective charge without a named credit/refund. Prepaid purchase and refund events reconcile to their lot movements, not a fictitious incurred charge. One $100 charge settled by $60 and $40 events keeps two cash dates and one charge identity.
- `plan_capacity_pool`: held plan, pool key, limit and scope versions, evidenced comparable
  consumption-weighted capacity, capacity-share method and period. `plan_beneficiary_use`:
  plan period, pool, beneficiary key, measured allocation-weighted units, assigned used fee,
  and evidence ids. Uncaptured and unused shares have no beneficiary.
- `waiting_cost_schedule`: account key, configured zone, rate and local band, effective instant
  and source version. The account zone is the default until explicitly changed; a wait crossing
  a band boundary is split by elapsed time in each band (decision 20).
- `plan_period_close`: `plan_period_id`, per-account/limit/pool consumption-allotment version manifest and separate per-pool allocation-price version manifest, `plan_fee_usd`,
  `plan_call_estimates_usd`, `true_up_usd`, `uncaptured_usd`, `unused_usd`,
  `remainder_unsplit_usd`, `identity_residual_nano` (must be 0), `seen_units`, `capture_coverage`,
  `coverage_is_upper_bound`, `input_manifest_id`, `correction_frontier_id`,
  `billing_calendar_version_id`, `fee_evidence_state` (`expected` or `evidenced`),
  `close_evidence_state` (`resolved`, `no_reading` or
  `rolling_unresolved`), `closed_at_utc_ms`.
  Its immutable input manifest names effective call estimates, component versions, reading ids,
  fee evidence and calendar versions. The correction frontier fixes which linked corrections
  were known at close. Later changes add linked adjustments, not silent recomputation.
- `batch_price_approval`: `approval_id`, `batch_signature`, `batch_id` (empty until submission),
  `provider`, `model`,
  `approved_high_usd` (empty without an evidenced high end), `unresolved_exposure_acknowledged`, `estimate_method`, `price_approval_state`
  (`waiting`, `approved`, `refused`, `expired`), `requested_at_utc_ms`, `decided_at_utc_ms`,
  `expires_at_utc_ms`, and who decided. An approval binds an evidenced high end when one exists,
  otherwise it records explicit acknowledgement of unresolved exposure, and the checked caps.
  An approval request whose evidenced high end exceeds a cap is recorded `refused`. Submission
  re-checks any current evidenced high end against every cap at submission time, so
  an approval alone is never a pass. The build-flow gate tests that a held batch whose high end
  exceeds a cap cannot submit.
- `price_source_gap`: `price_source_gap_id`, `price_version_id`, `usage_unit`,
  `other_source_name`, `other_usd_per_million`, `gap_fraction`, `alarm_raised`, `gap_state`
  (`open`, `explained`), the explanation, `recorded_at_utc_ms`.
- `bill_line`: `bill_line_id`, provider and account, external bill id, external line id and
  revision id (unique together), predecessor revision id, billing interval, usage date, posting
  date, native amount and currency, source evidence id and import instant. Reimport of one source
  revision is idempotent; a revised bill links to its predecessor and changes the effective
  amount through an approved correction.
- `bill_match`: bill-line revision id, money-row correction-chain id, signed matched amount in
  native currency and USD, FX evidence id, FX date, conversion rule, rounding stage and match
  state. For each bill-line revision, signed matches plus its separately reported unmatched
  balance equal the signed effective bill amount. For each net money correction chain, signed
  matches plus its separately reported unmatched balance equal the effective net money amount.
  Neither side may allocate the same amount twice. Native-currency conservation precedes FX
  conversion; exchange differences and aggregate rounding differences are separate adjustments,
  not hidden match errors. A wrong matched amount is a difference, not a rounding note. The
  matched share of a bill period's billed dollars is reported, and a period counts as reconciled
  only when that share reaches the declared match threshold of all billed dollars and every stored match survives
  recomputation. Storing an open gap never counts as a match. The build-flow gates test both the threshold and the
  recomputation, so billed dollars cannot stay unexplained while the gates pass (INTENT.md:13).
- `savings` gains a whole-number key `saving_id` and the column `saving_kind` (`measured`,
  `counterfactual`, `avoided_overage`). The measured and counterfactual kinds together are
  guarded savings, the third axis (INTENT.md:83-91). Avoided overage is its own kind and is
  never added to the other figures. The API-price value of plan usage (rule 13) is a separate
  figure kept on the plan call rows, not a saving: the value of plan usage at API prices, less
  the fee or not, is not a measured or counterfactual saving. The build-flow gate for the
  receipt's third figure tests that guarded savings is preserved as its own axis, not replaced
  by API-price value.

`money_evidence` retains immutable provider responses, price passages, reading payloads, bills
and daily provider totals with source identity, content hash, acquisition time and accounting
reference. Retention and deletion records say what remains available to reproduce a calculation.
Every authoritative input and direct-write transition names evidence or an audited change.

`money_decision_snapshot` stores the immutable selection instant, selected baseline, versioned
quality rule, quota state, deadline, predicted completion, timing and resulting attempt ids. Its candidate rows record every
considered route, eligibility reason (including whether predicted completion meets the deadline), measured quality, quantities, component costs, time and
reset assumptions, and the price, weight and allotment versions used. Forecast and settled
outcomes remain linked to the same decision.

Each savings row names the decision, baseline candidate, actual attempts, counterfactual and
actual component manifests, gross or net basis, forecast or settled state, and correction link.
API-price value and avoided overage stay on separate axes. Settlement can reverse an earlier
saving when a bill proves coverage differed from the admission snapshot.

## Indexes

Every table named in section 4 has an index below. `U` means unique, `N` means nonunique;
`today` is present in this worktree and `new` is required by this design. Column order is left
to right. A primary key counts as an index. A query named in the last column is a required
consumer, not a suggestion. New multi-column indexes cover the tick-and-tie anti-joins and
aggregates as well as normal reads. All tables here need at least one index.

| Table | Columns in index order | Kind | Status | Query or check served |
|---|---|---|---|---|
| `call_usage` | `usage_id` | U | new | Money-to-usage foreign-key resolution; per-call tie |
| `call_usage` | `usage_dedup_key` | U | new | Idempotent direct/miner import |
| `call_usage` | `provider, provider_request_id` | U when request id present | new | Merge captures with the same provider identity |
| `call_usage` | `usage_identity_state, possible_duplicate_of_usage_id` | N | new | Open identity-gap coverage; exclusion of held-out rows from totals and receipts |
| `call_usage` | `duplicate_group_id, usage_id` | N | new | Held-out group membership and exposure |
| `call_usage` | `root_attempt_id, attempt_id` | N | new | Retry and timeout chain |
| `call_usage` | `call_id, usage_id` | N | new | Call-to-usage and per-call tie |
| `call_usage` | `provider, occurrence_start_utc_ms, usage_id` | N | new | Provider and day tie; bounded-time capture |
| `call_usage` | `plan_period_id, occurred_at_utc_ms, usage_id` | N | new | Plan-month tie and close |
| `call_usage_quantity` | `usage_id, usage_unit` | U | new | Recompute each usage row; reject duplicate unit |
| `call_usage_quantity` | `usage_unit, usage_id` | N | new | Unit totals for allowance estimate |
| `call_usage_quantity` | `coverage_state_at_admission, usage_id` | N | new | Covered, overage and unknown quantity tie |
| `call_usage_quantity` | `published_not_counted, usage_id` | N | new | Audit provider not-counted notes against both applied weight versions (pull request 16) |
| `call_usage_limit_consumption` | `usage_id, usage_unit, plan_limit_key, pool_key` | U | new | Reproduce each applicable limit's consumption independently |
| `usage_unit_definition` | `usage_unit` | U | new | Validate a quantity or rate unit |
| `spend_events` | `id` | U | today | Ledger identity and correction links |
| `spend_events` | `day` | N | today | Existing receipt day range |
| `spend_events` | `period` | N | today | Existing accounting-month receipt |
| `spend_events` | `occurred_at_utc_ms` | N | today | Existing instant-range reads |
| `spend_events` | `usage_id, id` | N | new | Usage-to-money lookup; missing-money anti-join; per-call tie |
| `spend_events` | `entry_kind, usage_id, id` | N | new | Missing-usage anti-join by call kind |
| `spend_events` | `provider, occurred_at_utc_ms, usage_id` | N | new | Provider and day tie |
| `spend_events` | `plan_period_id, entry_kind, usage_id` | N | new | Plan-month tie and close |
| `spend_events` | `payment_evidence_id` | U when present | new | Idempotent fee payment recognition |
| `settlement_event` | `provider, account_key, source_settlement_id` | U | new | Immutable payment/refund identity and dated cash projection |
| `charge_settlement_allocation` | `settlement_event_id, charge_correction_chain_id` | U | new | Charge settlement conservation across instalments |
| `charge_settlement_allocation` | `charge_correction_chain_id, settlement_event_id` | N | new | Unpaid charge balance |
| `money_calculation_component` | `money_row_id, axis, usage_unit, component_version_id` | U | new | Reproduce each row axis without conflating plan and API rates |
| `money_calculation_component` | `price_version_id, money_row_id` | N | new | Price change lineage |
| `money_evidence` | `evidence_id` | U | new | Immutable content and retention record |
| `money_evidence` | `provider, account_key, source_identity` | N | new | Source identity and duplicate import |
| `price_source_check` | `price_source_check_id` | U | new | Append-only reread history |
| `price_source_check` | `price_version_id, checked_at_utc_ms` | N | new | Price evidence chronology |
| `duplicate_group` | `duplicate_group_id` | U | new | Adjudication and exposure |
| `duplicate_group_member` | `duplicate_group_id, usage_id` | U | new | Complete candidate membership |
| `billing_calendar` | `billing_calendar_version_id` | U | new | Versioned account billing membership |
| `billing_calendar` | `provider, account_key, effective_from_utc_ms` | N | new | Billing zone and renewal rule at usage instant |
| `reporting_calendar` | `reporting_calendar_version_id` | U | new | Versioned reporting zone and cutoff |
| `spend_events` | `day, entry_kind, usage_id` | N | new | Receipt and day tie |
| `dated_price` | `price_version_id` | U | new | Row identity and stamped-rate resolution |
| `dated_price` | `price_kind, provider, model, usage_kind, service_tier, region, effective_from_utc_ms` | N | new | Price lookup at call instant; filter context, time band and end instant |
| `dated_price` | `account_key, provider, model, effective_from_utc_ms` | N | new | Negotiated price at instant |
| `dated_price` | `held_plan_key, account_key, plan_limit_key, pool_key, plan_period_id, effective_from_utc_ms` | N | new | Pool-specific plan lane price at instant and close |
| `dated_price_unit_rate` | `price_version_id, usage_unit` | U | new | Fetch all unit rates for chosen price |
| `price_time_band` | `time_band_id` | U | new | Band identity |
| `price_time_band` | `provider, effective_from_utc_ms` | N | new | Applicable bands at call instant |
| `published_plan` | `published_plan_key, effective_from_utc_ms` | U | new | Held-plan resolution; one version per terms change under a stable key |
| `published_plan` | `provider, effective_from_utc_ms` | N | new | Published plan at period start |
| `published_plan_limit` | `plan_limit_key, effective_from_utc_ms` | U | new | Reading-to-limit resolution; a dated promotion under the same key |
| `published_plan_limit` | `published_plan_key, effective_from_utc_ms` | N | new | Applicable limits at period start |
| `plan_limit_model_scope` | `plan_limit_key, limit_effective_from_utc_ms, model` | U | new | Versioned membership and duplicate prevention |
| `plan_limit_model_scope` | `model, plan_limit_key, limit_effective_from_utc_ms` | N | new | Limits a served model consumes at an instant |
| `plan_consumption_weight` | `published_plan_key, account_key, plan_limit_key, pool_key, model, usage_unit, service_tier, context_min_tokens, context_max_tokens, time_band_id, reasoning_level, effective_from_utc_ms` | U | new | Dated per-limit consumption weight; reasoning dimension only when evidenced |
| `plan_fee_allocation_weight` | `published_plan_key, account_key, plan_limit_key, pool_key, model, usage_unit, service_tier, context_min_tokens, context_max_tokens, time_band_id, reasoning_level, effective_from_utc_ms` | U | new | Dated pool allocation weight distinct from capacity |
| `plan_weight_accuracy` | `held_plan_key, plan_week_start_utc_ms, plan_limit_key` | U | new | Per-plan weekly predicted versus observed reading gate |
| `prepaid_credit_lot` | `provider, account_key, purchase_identity` | U | new | One cash purchase and conserved lot |
| `prepaid_credit_movement` | `lot_id, movement_id` | U | new | Use, refund and expiry chronology |
| `plan_capacity_pool` | `held_plan_key, period_start_utc_ms, pool_key` | U | new | Independent capacity shares |
| `plan_beneficiary_use` | `plan_period_id, pool_key, beneficiary_key` | U | new | Measured use and assigned fee per beneficiary |
| `waiting_cost_schedule` | `account_key, effective_from_utc_ms` | U | new | Versioned waiting time zone and bands |
| `plan_period` | `plan_period_id` | U | new | Period identity and fee-row resolution |
| `plan_period` | `held_plan_key, period_start_utc_ms` | U | new | Idempotent period open; plan month lookup |
| `plan_period` | `fee_money_row_id, period_start_utc_ms` | N | new | One evidenced fee row to many funded months |
| `plan_period` | `period_state, period_end_utc_ms` | N | new | Due plan-month close |
| `plan_limit_reading` | `plan_limit_reading_id` | U | new | Reading identity |
| `plan_limit_reading` | `held_plan_key, plan_limit_key, read_at_utc_ms` | N | new | Window evidence and allowance |
| `plan_limit_reading` | `held_plan_key, reader_bucket_label, read_at_utc_ms` | N | new | Unmatched-bucket report |
| `plan_allotment_estimate` | `allotment_estimate_id` | U | new | Price-version and close evidence |
| `plan_allotment_estimate` | `held_plan_key, account_key, plan_limit_key, pool_key, effective_from_utc_ms` | N | new | Scoped allowance and separate allocation-scale version at instant |
| `plan_period_close` | `plan_period_id` | U | new | Idempotent close and identity check |
| `batch_price_approval` | `approval_id` | U | new | Hold identity |
| `batch_price_approval` | `batch_signature, price_approval_state, requested_at_utc_ms` | N | new | Find current approval for a batch |
| `batch_price_approval` | `batch_id, approval_id` | N | new | Submitted batch to approval history; empty while waiting |
| `batch_price_approval` | `price_approval_state, expires_at_utc_ms` | N | new | Expire waiting holds |
| `price_source_gap` | `price_source_gap_id` | U | new | Gap identity |
| `price_source_gap` | `price_version_id, gap_state` | N | new | Open gaps for a price version |
| `price_source_gap` | `gap_state, alarm_raised` | N | new | Alarm queue |
| `bill_line` | `bill_line_id` | U | new | Bill identity and match |
| `bill_line` | `provider, account_key, external_bill_id, external_line_id, revision_id` | U | new | Idempotent source revision import |
| `bill_line` | `provider, account_key, bill_period_start_utc_ms` | N | new | Bill-month reconciliation |
| `bill_match` | `bill_line_id, money_correction_chain_id` | U | new | Bill-to-money resolution; duplicate prevention |
| `bill_match` | `money_correction_chain_id, bill_line_id` | N | new | Money-to-bill resolution |
| `savings` | `saving_id` | U | new | Savings identity and corrections |
| `savings` | `day` | N | today | Existing daily savings report |
| `savings` | `saving_kind, day` | N | new | Savings by kind in receipt |
| `money_decision_snapshot` | `decision_snapshot_id` | U | new | Reproduce route selection and settlement |
| `money_decision_candidate` | `decision_snapshot_id, candidate_id` | U | new | Complete candidate comparison |
| `money_report_manifest` | `report_manifest_id` | U | new | Issued report identity and cutoff |
| `money_report_contribution` | `report_manifest_id, source_row_id, axis` | U | new | Exact issued-report membership |
| `calls` | `id` | U | today | Usage-to-call resolution |
| `calls` | `ts` | N | today | Existing time-range call reports |
| `calls` | `executor` | N | today | Existing lane activity receipt |
| `calls` | `kind, ts` | N | today | Existing kind/time call reports |
| `models` | `id` | U | today | Price-row model resolution |
| `spend_audit` | `id` | U | today | Ordered audit-chain verification |
| `spend_audit` | `event_id` | N | today | Audit history of a money row |
| `ledger_locks` | `period` | U | today | Closed accounting-period lookup |

The existing `spend_events` schema also has single-column indexes on `org`, `conv_id`,
`source`, `batch_id`, `dedup_key`, `reconciled`, `model_kind` and `status`, plus composites on
`(source, cost_type, cost_basis, provider, model, intent)`, `(source, occurred_at, conv_id)`
and `(source, conv_id, occurred_at)`; these serve existing ledger reads, not the new tie. The
existing `calls` schema also indexes `chain`, `intent`, `outcome`, `retry_of`, `fell_from`,
`settlement_complete` for incomplete rows, `(call_class, origin_session)`,
`(kind, provider, model, intent)` and `(finish, ts)`. The table definitions and index builders
are at `store/money_ledger/ledger.py:130`, `:327`, `:646-690`,
`store/call_corpus/calls.py:440-453`, `store/call_corpus/calls.py:529-545`,
`analyze/measurement/guard.py:132-136`, and
`store/reference_data/catalog_schema.sql:3-22`. New indexes are added in the same schema
migrations as their tables, with query-plan and idempotence checks. The supporting-table matrix
below is part of the same schema contract. Receipt rollups are rebuildable caches; pull request
4 inventories their money measures and pull request 24 verifies their keys and indexes.

### 6.13 Supporting-table key, index and reference contract

This matrix covers every additional table named in the dictionary. The named key is a unique
index or primary key; the access index is additional unless it repeats the key. Pull request 24
adds missing keys and indexes in the table's owning migration and rejects duplicate dimensional
rows before adding a unique key. Nullable rollup dimensions are normalized in the key so two
equal groups cannot occupy separate rows. A derived rollup has no stored foreign key: one source
row can contribute to zero or many rollup groups and one group summarizes zero or many source
rows. A state, dirty, source-list or schema row has no foreign key unless stated below.

| Table | Key | Access index | Reference cardinality |
|---|---|---|---|
| `decisions` | `decision_id` | `(call_id, decision_id)`, `(day, project)` | A legacy decision names zero or one `calls.id`. Its immutable `money_decision_snapshot` can link several resulting attempts and every candidate; a call can still have zero or many decisions. |
| `cost_predictions` | `job_id` | `paired_ts` | Each prediction names zero or one `batch_jobs.batch_id` when its job id is a batch id; a batch may have zero or one prediction. No foreign key is inferred from unrelated job ids. |
| `gate_ledger` | `sig` | key | One gate signature has zero or many history, call and latency observations; each such observation has zero or one extant gate row. |
| `gate_eval_history` | `id` | `(intent, signature, timestamp_utc_ms)`, `(signature, timestamp_utc_ms)` | Each row refers by signature to zero or one `gate_ledger` row; one gate row has zero or many evaluations. |
| `gate_calls` | `gate_call_id` | `sig`, `model`, `(truncated, model)` | Each row refers by signature to zero or one `gate_ledger` row; one gate row has zero or many calls. |
| `gate_latency` | `gate_latency_id` | `(sig, model)` | Each row refers by signature to zero or one `gate_ledger` row; one gate row has zero or many latency observations. |
| `batch_jobs` | `batch_id` | `status` | One batch has zero or many `batch_price_approval` versions; each approval names one batch signature and zero or one submitted batch. |
| `offload_pending` | `offload_key` | `batch_id` when present | Each pending offload names zero or one `batch_jobs` row by `batch_id`; a batch has zero or one pending offload. |
| `spend_daily_rollup` | `(day, grain_key)` | `(day, grain_key)` | Derived from `spend_events`. |
| `spend_daily_project_rollup` | `(day, is_meta, reconciled, status, cost_basis, currency, project_primary, recon_marker, money_sign)` | `(day, project_primary)`, `(project_primary, day)` | Derived from `spend_events`. |
| `spend_daily_push_rollup` | `(day, provider, model, cost_type, is_meta, project_primary)` | `day` | Derived from `spend_events`. |
| `spend_daily_receipt_est_rollup` | `(source, day, org, team, project_primary, cost_basis)` | `day` | Derived from `spend_events`. |
| `spend_daily_receipt_activity_rollup` | `(day, project_primary, intent)` | `day` | Derived from `spend_events`. |
| `spend_daily_project_est_rollup` | `(source, day, org, team, project_primary)` | `day`, `(project_primary, day)`, `(team, day)` | Derived from `spend_events`. |
| `receipt_daily_settlement_rollup` | `(day, project)` | `(day, project)`, `(project, day)` | Derived from `calls`. |
| `receipt_basis_totals` | `(day, basis)` | key | Derived from `spend_events`. |
| `spend_daily_project_est_sources` | `(day, source)` | key | Derived from `spend_events`; each source/day pair summarizes zero or many events. |
| `rollup_day_fingerprint`, `rollup_dirty_day`, `spend_daily_push_dirty`, `spend_daily_receipt_est_dirty`, `spend_daily_project_dirty`, `spend_daily_project_est_dirty`, `receipt_daily_settlement_dirty` | `day` on each table | key on each table | No foreign keys; each day has zero or one marker in each table. |
| `rollup_cache_state`, `rollup_trigger_schema`, `spend_daily_push_state`, `spend_daily_receipt_est_state`, `spend_daily_project_state`, `spend_daily_project_est_state`, `receipt_daily_settlement_state`, `receipt_daily_settlement_schema`, `rollup_published_frontier`, `rollup_publisher_lease`, `rollup_capture_trust`, `receipt_change_frontier`, `receipt_identity_frontier`, `rollup_audit_cursor` | `singleton` on each table | key on each table | No foreign keys; each table has zero or one state row. |
| `rollup_event_change`, `receipt_event_identity_change` | `sequence` on each table | `(day, sequence)` on `rollup_event_change`; `(event_id, sequence)` on `receipt_event_identity_change` | Each change records zero or one extant `spend_events` row after deletion; one event can produce zero or many changes. |

The rollup maintenance gate compares each projected money measure with source rows after a
write, correction and deletion. Every named table is counted in the schema gate; a newly
discovered table in the dictionary or schema inventory without a row here fails it.

### 6.14 Issued-report contract

`money_report_manifest` fixes report scope, accounting basis, reporting zone and calendar
version, ledger cutoff, calculation version, rounding rule, source-row frontier and issue time.
`money_report_contribution` retains the effective row ids, row versions, axis and signed
nano-dollar contribution. Rebuildable daily rollups are caches, not issued-report evidence.
Convert each net report total from integer nano-dollars to server micro-dollars once, with the
manifest's rounding rule; never round each source row before summing. A report issued Monday
with project A at $100 remains reproducible after Tuesday's −$20 correction and $30 move to
another project, while Tuesday's current A becomes $50.

## 7. The one cost function

One function answers "what does this usage cost". Every other price function calls it.

```python
cost_of_usage(
    *,
    usage_kind,      # "realtime_metered", "batch_metered" or "subscription_lane"
    provider,        # the provider that served
    model,           # the model that served
    at,              # the served instant with zone, or an explicitly bounded date interval
    quantities,      # {usage unit: (whole number or unknown, reported/estimated/not_known)}
    service_tier,    # the provider's tier, or NOT_KNOWN
    reasoning_level, # requested or reported reasoning, or NOT_KNOWN
    context_length,  # the input tokens that decide the context band, or NOT_KNOWN
    region,          # the provider's region, or NOT_KNOWN
    held_plan,       # a held plan key or NOT_KNOWN for a plan call; None for a metered call
    account,         # the paying account key, or NOT_KNOWN
) -> UsageCost
```

### 7.1 Arguments

- All eleven are named and none has a default. Rule 9 lists the first five. Rule 9I lists the rest:
  batch or live is part of `usage_kind`; then service tier, reasoning level, context length, region, plan, account.
- `NOT_KNOWN` is an explicit marker. A caller that does not know a value says so. Leaving the
  argument out is an error. This is decision 1.
- `quantities` holds whole numbers. A caller whose counts are estimates passes the estimates, and
  the usage row records that they are estimates. A caller with no count at all does not ask for a
  cost: the usage row keeps the quantity empty and the money row says `quantity_not_known`.
- A count that is not known before the call is bounded for admission when evidence supports a
  finite bound. An example is an
  image sent to a model that has no rule for turning an image into tokens (dictionary P7-a). The
  caller passes a sourced high-end count for an image of that size when one exists. The
  usage row later records the count the provider reports. With no finite bound, the no-evidence
  admission rule below applies.
- `at` carries its precision or interval. When only a day is known, the entire dated interval
  is priced. A price changing at noon makes the result estimated unless the same rate covers
  the whole interval. Quantity basis passes through to every component and the result.

### 7.2 Result: `UsageCost`

| Field | Meaning |
|---|---|
| `amount_usd` | A complete amount when every unit is counted and has a sourced rate or decision 15's catalogue-wide proxy. A proxy total is always estimated. Without either rate, empty, with a separate priced subtotal and count of unpriced units. |
| `label` | `exact` only with provider-reported quantities, precise-enough time and exact selected rate evidence. Otherwise `estimated`; `floor` only with a proved lower bound. |
| `low_usd`, `high_usd` | Evidenced bounds only. A catalogue maximum may appear separately as a non-evidenced estimate-range high end, never as `high_usd` or a cap ceiling. An absent bound is named and warned about. |
| `method` | One word from a fixed list, given below. |
| `basis` | The price rows and sources used. With no dated price evidence for the model: no direct evidence, with the source rows that supplied a rate or catalogue-wide proxy (decision 15). |
| `weighted_units` | For a plan call: the usage after weights. Empty for a metered call. |
| `quantity_basis`, `time_precision`, `time_interval` | The basis for each count and the full time uncertainty, preserved through money components. |
| `unpriced_units`, `priced_subtotal_usd`, `rate_state` | `rate_not_known` identifies units without a sourced rate and remains a counted, disclosed gap even when a catalogue-wide proxy supplies an estimated total. Without a proxy, show the priced subtotal and count of unpriced units, never a complete total. |

| Label | When | `low_usd` | `high_usd` |
|---|---|---|---|
| `exact` | A selected exact row covers the full time interval, every quantity is provider-reported and every unit has an exact rate. | the amount | the amount |
| `estimated` | Every other case that is not a floor. | A lower bound when known; empty when no finite quantity lower bound is known. | The high end when a finite rate and quantity bound exist. |
| `floor` | Dated evidence proves the selected rate is a lower bound for this usage. | the proven lower bound | Only an independently evidenced upper bound. |

An estimate uses sourced rates after any closest-model selection has been judged and recorded,
or decision 15's catalogue-wide proxy when no sourced unit rate is found.
Its high end exists only when evidenced, exhaustive rate and count bounds cover every unit:

- Metered call: each quantity times the highest rate for that unit among the provider's price rows
  in force at the instant. If none is in force, its nearest later rows as historical proxies. When no dated price
  evidence exists for the model, the rate is the first of these that exists (decision 15): the
  same model's rate from any other dated source; the highest dated rate for the same provider,
  direction and row kind on that date; applicable dated catalogue evidence for the priced unit.
  Generic same-kind rows across providers do not by themselves supply a sourced rate. If no
  catalogue row prices the unit at all — today
  the shipped rates cover tokens only, so an image or a search call has none (dictionary P1) —
  the rate is sought in rule 7E's evidence order. A catalogue maximum can describe a non-evidenced
  estimate range, but cannot prove an upper bound or justify refusal. With no sourced unit rate,
  use the median of the dated catalogue's
  rates for the same unit kind and direction across all providers, naming the source rows;
  label the total `catalogue-wide proxy, low confidence` and estimated, never exact or a bound
  or ceiling. The highest of those rows may be shown separately as a non-evidenced estimate-range
  high end, never as the estimate, `high_usd` or a reason to refuse. For $2, $4 and $9 per million,
  one million units estimates $4; the optional range high end is $9, not an evidenced ceiling.
  Retain `rate_not_known` as a counted disclosed gap. With no catalogue-priced
  row for that unit kind, retain its units and flag, show only the priced subtotal and unpriced-unit
  count, and alert for a price to be added.
- Plan call: a positive, labelled estimate from the separate allocation scale in section 8.1;
  a configured provisional scale is used when provider numeric evidence is absent.

Caps check a finite evidenced `high_usd` when one exists (rule 7F). A missing price never blocks
a call: use a sourced estimate or catalogue-wide proxy when available, warn, and disclose any
`rate_not_known` units; with no catalogue-priced row for their kind, show only the priced subtotal
and unpriced-unit count and alert for a price. An absent evidenced ceiling is a named cap-exposure
gap, not a zero or a proxy ceiling; an evidenced high end over a cap still refuses. Only an
estimate-only paid batch waits for owner approval. Approval records unresolved exposure and
does not turn a proxy into a cap pass. A later rate creates a new version only through decision 12.

### 7.3 How a metered price is found

1. A `negotiated` row for the account that covers the instant. Propagate its stored evidence label. Method
   `negotiated_row`.
2. A `metered_list` row that covers the instant and matches tier, context band, region and time
   band. Propagate its stored `price_label`; `metered_list` alone does not make it exact. Method `dated_price_row`.
3. No row covers the instant, and a later one exists: the nearest later row. Label estimated
   historical proxy unless dated evidence proves a floor. Method
   `nearest_later_row`.
4. An estimated row recorded for the model. Label estimated. Method: that row's `price_method`.
5. No dated price evidence for the model: the sourced proxy of decision 15. Label
   estimated. Method `no_direct_evidence`. The rate is the first of these that exists: the same
   model's rate from any other dated source; the highest dated rate for the same provider,
   direction and row kind on that date; applicable dated catalogue evidence for the priced unit.
   Generic same-kind rows across providers are reserved for the fallback, not selected by their
   maximum. The basis records no direct evidence with the source used. If this search finds a
   sourced rate, use it. Otherwise use the catalogue-wide median proxy in section 7.2, with
   the optional non-evidenced estimate-range high end shown separately;
   retain `rate_not_known` and name its source rows. With no catalogue-priced row for that unit
   kind, return only a priced subtotal and unpriced-unit count and alert for a price.

After step 5, when rule 7E supplies rate evidence, a background job records one estimated row
for the model using that evidence order. "The closest model" is judged by a model, once, and recorded. It is never decided by
matching names. Later calls then use step 4. The copy of a public price list on the machine is
evidence for such an estimate only. It is never the price of a model that has a shipped row
(dictionary P3-a).

An estimated row is provisional. When higher-ranked rule 7E evidence arrives, the estimate is
worked out again from all available evidence and a proposed new row is prepared. Historical
money corrections and the price version they depend on take effect only after the dry run and
owner approval of decision 12. The old row is kept. A bill line that bears on the model prompts
this reconsideration even when it arrives later. The build-flow gate tests the proposed
reconsideration and approval boundary, not only reuse of the existing estimate.

A unit with no rate on the chosen row is priced by a recorded fraction of another rate
(`rate_basis` is `derived`) or by the provider's highest rate. The result is then estimated. It is
never silently the input rate (dictionary P4-d).

An argument passed as `NOT_KNOWN`: every row that could apply is priced. Candidate extrema
are sensitivity scenarios, not `low_usd` or `high_usd` unless evidence proves they bound the
actual applicable rate and quantity over the whole occurrence interval. The amount uses the row
for the standard tier and the default region as a labelled proxy; a $5 proxy with no exhaustive
rate evidence leaves `high_usd` empty and cannot certify a $5 ceiling. The label is estimated
unless all evidenced possibilities give the same amount.

A plan call is priced as in section 8.

### 7.4 Errors

| Error | When |
|---|---|
| `MissingCostArgument` | One of the eleven arguments was left out or is empty: no provider, no model, no quantities. The error names the argument. |
| `InvalidCostArgument` | A value outside what is allowed: a kind that is not one of the three; a unit not in the unit list; a quantity that is negative or not a whole number; an instant without a time zone; a plan given for a metered call, or `None` for a plan call; a held plan key that settings do not declare. |
| `PriceCatalogUnreadable` | The catalogue or the ledger database cannot be read. The function does not guess. |

Never a cost-function error: an unknown model, an unknown provider, no price row, no rate for a
unit, a plan with no reading. An unsourced unit retains `rate_not_known` and receives an
estimated catalogue-wide proxy total when possible; with no catalogue-priced row for its kind,
only the priced subtotal and unpriced-unit count are shown. Admission then applies the cap rule above.

### 7.5 What the function promises

- No model call and one lookup.
- The same answer on every machine for a list price (rule 10).
- The allocation price of a unit on a positive-fee plan is positive for recorded use even when
  its fitted consumption weight is near zero. The call retains both applied weights, their
  versions and any provider not-counted statement. A change of either weight version re-prices
  history only through decision 12; the month-end true-up absorbs timing differences. A plan
  with a zero fee has no plan lane price
  (decision 14): its calls record their tokens, no plan token price and no plan call amount is
  written, never zero, and its use is shown only as value at API prices, labelled free tier.
- Consumption weights determine capacity; allocation weights determine fee share (decision 16).
- Waiting cost uses the versioned account schedule zone and prices boundary crossings piecewise
  (decision 20). Each candidate predicts completion from the selection instant and must meet the
  decision deadline to be eligible. Among capability-, quality-, quota- and deadline-eligible
  candidates, choose the lowest forecast incremental real cash plus fee-allocation opportunity
  cost plus waiting value; retain all components and assumptions in the decision snapshot.
  Waiting value ranks routes but never enters incurred dollars. For a deadline at 12:00, a $1
  route predicted to finish at 12:01 is ineligible; a $2 route finishing at 11:59 wins.
- The API-price value of a plan call is the same function, asked with `usage_kind` set to
  `realtime_metered` and `held_plan` set to `None`.

## 8. Plan prices: the formulas

For one held plan. The frame items are F3 (plan lane price), F4 (allowance) and F5 (rows and
month end).

### 8.1 Plan lane price (F3)

```
F        the fee of the plan month            (plan_period.plan_fee_usd)
D        the length of the plan month
r        = F / D                              the fee per unit of time
L        the window length of the capacity limit
f(k)     the fee share of window k
         = the sum, over the plan months that k touches, of r x (the time of k inside that month)
         = F x L / D                          for a window wholly inside one plan month
f(k,pool) = the evidenced capacity share of f(k) assigned to that independent pool
wC       consumption weight of one unit     (account, limit, pool, model, unit, tier,
                                               context band, date; reasoning when evidenced)
wA       separate fee-allocation weight      (account, pool, model, unit, tier,
                                               context band, reasoning level, date)
uC(c,limit,pool) = sum of counted quantity x wC  limit-specific consumption of call c
uA(c,pool) = sum of covered_quantity x wA     covered allocation units of call c
aC(v)    the estimated consumption allotment for the evidenced window
         (plan_allotment_estimate.allowance_units)
aA(v)    estimated allocation-unit allowance for the same window, calibrated from
         aligned usage/readings (plan_allotment_estimate.allocation_scale_units);
         provisional and labelled when no reading exists
p(k,pool,vA) = f(k,pool) / aA(vA,pool)        the pool-specific plan lane price
e(c)     = sum over pools of uA(c,pool) x p(k,pool,vA)  covered plan estimate
```

- The plan lane price of one token of a type is `wA x p(k,v)`. Fresh input, cached input and output
  each have their own weight, so each has its own price (rules 4 and 4A).
- `p(k,pool,vA)` is stored as a pool-keyed `plan_lane_derived` price row with the one unit `allocation_weighted_unit`. The
  price per
  token type is the product of two stored rows, so it is not stored a third time.
- A price that differs by hour is a weight with a time band. The band is chosen by the call's
  instant in the band's own time zone (rule 4).
- `F` is required positive for every plan with a positive fee. A plan with a zero fee can be
  declared (decision 14): it has no plan lane price, because there is no fee to divide. Its calls
  record their tokens, and their use is shown only as value at API prices (rule 13), labelled
  free tier. No plan token price and no plan call amount is written for such a plan, never zero;
  the field that does not apply stays empty with the stated reason `free_tier`. The never-zero
  rule applies to every plan with a positive fee. The fee identity of section 8.3 is not computed
  for a zero-fee plan. A plan month whose expected fee share is nonpositive
  does not open. A declared fee is estimated until payment evidence exists and never enters
  real dollars merely because a period opened.
- `aC(v)` is the evidence-based `allowance_units` when numeric consumption evidence exists;
  it is positive and finite when used for capacity inference, and unresolved otherwise. `aA(v)`
  is a separate positive allocation scale fitted from aligned allocation units and the
  provider's used fraction, or a labelled configured provisional value with its source version. An API
  price comparison is a separate figure and never changes allotment. Every positive-fee plan
  lane must receive a positive estimated allocation price, using a versioned configured initial
  scale and weight with an evidence-gap warning where provider numeric evidence is absent. If
  even that configured price is missing, report `rate_not_known`, count the lane as a disclosed
  pricing gap and admit the call under section 7.2; this fails the plan-price coverage gate.
  A nonpositive *present* denominator is a data error, distinct from a missing denominator.
  Unknown consumption weights never produce an inferred capacity figure. For 100
  units with 60 covered, 40 overage and a $1 allocation rate, `e(c)` is $60; the 40 units enter
  only the separately priced overage row.
- `f(k,pool)` and `aA(v,pool)` are positive, so `p(k,pool,vA)` is positive. Allocation weights are positive for
  priced use on a positive-fee plan. A published not-counted token kind can have a near-zero
  fitted `wC` while retaining a positive `wA`; no claim of provider consumption follows from
  the allocation. Each version is dated and sourced, and historical repricing follows decision 12.
- Price rows are dated and found by instant, and a plan's limits come in windows of hours, a week
  or a month. So a plan lane price can be read out by day, by week and by month (rule 4).
- This is the simple allocation price required first by owner ruling R-A. It may vary with the
  remaining week and month as readings change. Routing then uses remaining capacity, reset and
  expected-demand evidence to choose the least forecast cost among eligible measured-good
  routes under section 7.5; it discloses uncertain inputs and does not turn this price alone into
  a saving claim. For example, a
  $100 fee and 100-unit allotment give $1 per unit, but near expiry with 90 units unused a
  $0.50 API route can still be dearer in incremental cash; with one unit left and later $10
  demand, using the last covered unit now can be dearer than $1. The route gate tests both
  capacity cases rather than selecting from the initial price alone.

For a shared plan, `f(k)` is first split among independent pools by evidenced capacity shares
and then its used part among beneficiaries by measured `uA`. Unused stays unassigned (decision
19). A pool with unknown comparable capacity has an unresolved share, not an invented one.

The capacity limit is the limit that counts all models and allows the fewest weighted units per
plan month: allowance times `D / L`. When that cannot be told, it is the limit with the longest
window. The other limits restrict use and carry no fee.

### 8.2 Allowance (F4)

For each provider reading interval `k` of a limit, align both measures to the same evidenced
span. The baseline fraction at the interval start and the later fraction must refer to that
span; a reset, rolling-window overlap or unknown intervening usage prevents a complete proof:

```
U(k)     consumption-weighted units spendguard saw within the evidenced interval
g(k)     provider fraction used within that same interval
s        provider display step and rounding convention
proof(k) = U(k) / upper_bound(g(k), s) when an upper bound is evidenced
```

Keep the lower and upper fraction bounds allowed by the provider's display rounding. Usage that
spendguard did not see makes `U(k)` too small. Only an aligned, complete interval with a known
rounding bound supports a lower capacity proof. A reading at 10% followed by 90 observed units
in an unobserved tail does not establish an allotment of 909 units. Mark that tail unresolved.
The allowance is taken in this order:

1. The published allowance, when the provider publishes one in weighted units and the fact is
   confirmed. Method `published_allowance`.
2. Otherwise use the strongest aligned `proof(k)` among intervals with material, evidenced
   fraction movement. Never divide usage from one span by a fraction from another. Method
   `measured_interval`.
3. With no reading and no published allowance: the evidence of the closest published plan of the
   same provider, scaled by its published multiple; failing that, a configured positive initial
   estimate only when its provider-published numeric basis and source are recorded. Otherwise
   the numeric consumption allowance remains unresolved. These are estimates, never capacity proofs.
4. Retain the selected evidence-based `allowance_units` for capacity and a separate
   `allocation_scale_units` for fee pricing. An equivalent API rate may be shown beside the
   plan price, but never changes either scale.
   A $100 fee and ten measured consumption units establish ten capacity units even when API
   price is $1; do not turn capacity into 100 units. If the aligned allocation scale is also
   ten units, its separate lane price is $10 per allocation unit.

- The allowance is always labelled estimated.
- A changed figure is a new version. Old versions are kept.
- The minimum movement, the evidence span and the 10% alarm of rule 1 are settings, not literals.
- The evidence span never crosses a change of the published limit, such as a dated promotion.
- A measured proof from a complete interval can be a lower capacity bound; a closest-plan or
  configured estimate is not. Retain evidence-backed alternative allotments or bounds when
  available, else record `no_bound`. Show routing sensitivity without an invented confidence
  interval: a $100 fee with consumption-allotment scenarios of 50, 100 and 200 capacity units
  changes headroom only. Separately evidenced allocation-scale scenarios of 50, 100 and 200
  allocation units imply $2, $1 and $0.50 per allocation unit, bracketing a $0.75 API route.
  Neither set substitutes for the other. New evidence creates dated versions and approved linked
  corrections. Admission checks plan limits separately from this price.

### 8.3 Rows and month end (F5)

During the plan month, each plan call gets a money row: real side `covered_by_plan_fee`, estimated
side `e(c)` at the version in force at the call. A plan with a zero fee is excepted: it has no
plan lane price, so its calls record their tokens and the value at API prices labelled free tier,
and the fee identity below is not computed for it (decision 14).

Consumption-weight accuracy is reported per plan and week against provider fractions before a
measured capacity claim is used. Allocation weights and their scale price calls; consumption
weights alone infer capacity. A no-reader plan retains labelled estimates.

When the plan month and its last window have ended, the plan month is closed with the scoped
closing consumption allowances `aC*` and separate per-pool allocation scales `aA*` from its
manifests. Each `aC*` is never smaller than
the consumption-weighted units seen in any one window. If a
published allowance is smaller than what was seen, the close uses what was seen and records the
contradiction: the weights are wrong or usage was counted twice.

```
e*(c,pool)     = uA(c,pool) x f(k,pool) / aA*(pool)   the call at that pool's closing allocation scale
e*(c)          = sum over pools of e*(c,pool)
captured(k,pool) = sum of e*(c,pool) over calls in window k
used(k,pool)   = f(k,pool) x g(k,pool) when that pool's provider use fraction is evidenced
uncaptured(k,pool) = used(k,pool) - captured(k,pool)
unused(k,pool) = f(k,pool) - used(k,pool)
captured(k), used(k), uncaptured(k), unused(k) = sums of their per-pool components
```

For fee shares $60 and $40 with separate allocation scales of 60 and 20 units, the
closing rates are $1 and $2 per unit. One covered allocation unit in each pool costs
$1 + $2 = $3 at close; using one denominator for both pools fails.

Each of the three parts is zero or more only when `captured(k,pool) <= used(k,pool)` in every
pool; otherwise close
reports a reconciliation failure and cannot claim a resolved split. With fee $100, evidenced
provider use 20% and captured estimates $60, evidenced used is $20 and evidenced unused $80;
the $40 overcapture is a reported mismatch, never another $40 of use. Until corrected, the
identity posts captured $60 plus a named $40 remainder, not a resolved $80 unused row. Resolve
it with evidence and an approved allocation correction. A zero arithmetic residual alone
cannot pass this gate.

A plan month takes a share of each window: the fee it gave the window, divided by `f(k)`. For a
window wholly inside the plan month the share is 1. A window that crosses the end of a plan month
is divided between the two plan months by time (decision 4).

```
captured_M     = the sum over windows of  share x captured(k)
uncaptured_M   = the sum over windows of  share x uncaptured(k)
unused_M       = the sum over windows of  share x unused(k)
                 + the fee share of any time that no window covered
preclose_M     = net effective plan-call estimates at the recorded correction frontier
true_up        = captured_M - preclose_M
```

Month-end identity:

```
preclose_M + signed true_up + uncaptured_M + unused_M  =  F
```

It holds because the shares of a plan month add up to its fee. When evidence resolves the split,
the close writes `plan_true_up`, `uncaptured_plan_usage` and `plan_fee_unused` rows. When the
split is unresolved, it writes `plan_true_up` and one `plan_fee_remainder` row in place of the
two unproved parts. Intermediate calculations retain precision. The final close component takes
the nano-dollar rounding remainder so stored components sum exactly to the month fee. The close
stores the residual of the identity, which must be 0 nano-dollars. An expected fee can close the
estimated side with `fee_evidence_state = expected`; later payment evidence adds linked
  corrections after decision 12 approval and does not silently turn the original into a proved
  payment.

- **Capture coverage** = seen consumption-weighted units divided by independently evidenced used consumption-weighted
  units when that evidence exists. It is reported per plan at each close with an evidence state;
  without that denominator it is unresolved, never a fabricated percentage.
- **No reading for a window.** The part of its fee share beyond `captured(k)` cannot be split. The
  close writes it as one row, `plan_fee_remainder`, meaning "unused or not captured".
- **Kinds of window.** With fixed resets, windows follow one another and come from the reset times
  in the readings. With first-use windows, the time between two windows belongs to no window and
  its fee share is unused. With a rolling window there are no separate windows: the plan month is
  cut into stretches of the window's length so the fee identity can be written per stretch, but a
  reading at the end of a stretch reports the fraction used over the trailing window of the
  limit's length, which reaches into the previous stretch. A trailing-window reading does not
  prove consumption in an individual stretch. A rolling month closes with captured usage by
  call instant and one `plan_fee_remainder` for the fee not allocated to captured usage. Its
  `close_evidence_state` is `rolling_unresolved`; per-stretch used, uncaptured and unused are
  not asserted. The zero identity residual proves arithmetic only. Each trailing reading
  reports whole-window used fraction and whole-window capture coverage separately. A later
  source that resolves the temporal split adds approved linked corrections and changes the evidence
  state only after real-reader validation.

### 8.4 Real side of a plan

The real dollars of a plan are its evidenced incurred charges, dated to the invoice charge
or, when only a payment establishes a charge, to that payment evidence: exactly one
`plan_fee_charge` row per charge identity, no more. Evidence is an
imported invoice line or a recorded payment. Their source IDs are retained, but an invoice and
a payment for the same charge resolve to one stable `payment_evidence_id` before insertion.
When source IDs do not establish that identity, an agentic review of the complete evidence
must resolve it; an ambiguous second item remains open and creates no second real row.
Opening a period from settings creates only an expected estimated fee. Cash paid is recorded
separately on the settlement date; an unpaid invoice has incurred cost but no cash paid. On a longer term one
charge covers several months: divide its integer nano-dollars by the number of covered months
and give the last month the remainder. Each month holds one estimated allocation; no later
month creates another incurred charge row. The allocations sum exactly to the evidenced charge.
A prepaid purchase adds cash paid and a credit asset, not incurred cost. Credit use adds its
allocated paid basis to incurred cost and reduces that asset; face-priced provider usage is a
separate comparison, and subscription-included use adds no cost beyond the fee. Refund reverses cash paid and
reduces the asset; expiry adds a separately named incurred loss and reduces the asset. One lot's
movements conserve its face value and paid basis, so purchase plus use is never two cash
payments (decisions 17 and 18).

## 9. Algebraic close check

For a capacity window crossing two plan months, allocate its captured, uncaptured and unused
components in proportion to the fee each month contributed to the window. Reprice the calls at
the closing allowance. The true-up is the allocated captured component less the **net effective
pre-close estimates** at the recorded correction frontier; it may be positive or negative. An
original $30 estimate corrected by +$20 before close is $50: with captured $50 and unused $50,
true-up is $0, not another +$20. An original $80 corrected by −$20 is $60: with captured $60,
true-up is $0, not another −$20. Across months, signed corrections explain timing shifts. For
each month, `identity_residual_nano` is the fee less net estimates, signed true-up, uncaptured
and unused or unsplit remainder. It must equal zero. The input manifest reproduces that sum.
After close, an approved correction keeps the same effective fee identity by adding a balancing
signed close adjustment in the open posting period, linked to the immutable issued close. A
closed $100 fee with $40 captured and $60 unused followed by a +$10 estimate correction,
without new provider-use evidence, needs a linked −$10 true-up adjustment: effective captured
use remains $40 and unused remains $60. Both original and corrected views have zero residual;
an unbalanced $110 effective view fails.

## 10. What each row shows

| Row | `entry_kind` | Real side | Estimated side |
|---|---|---|---|
| Metered call, exact price and reported quantity | `metered_call` | The amount, state `computed`. `billed` once a bill line proves it. | The same computation: our forecast of the charge. Label exact only with precise enough time. |
| Metered call, estimated price or quantity | `metered_call` | State `pending`. | The best estimate, with label and evidenced range; `rate_not_known` remains a disclosed gap beside a catalogue-wide proxy estimate, or gives only the priced subtotal and unpriced-unit count when no catalogue row prices the kind. |
| Plan call | `plan_call` | State `covered_by_plan_fee`. | Weighted units times the plan lane price. |
| Plan call on a zero-fee plan | `plan_call` | State `not_real_money`. | State `free_tier`: no plan lane price and no plan call amount (decision 14); the tokens are recorded and the use is shown only as value at API prices, labelled free tier. |
| Paid overage | `overage_charge` | `pending` until a bill line proves it (rule 5D), then `billed`. | Until billed: the best estimate of the charge. The part the plan covered is on its own `plan_call` row. |
| Plan fee | `plan_fee_charge` | The charge only with invoice-line or recorded-payment evidence; no real row exists for an expected fee alone. | State `apportioned_to_plan_months`: the used and unused parts are the rows of its plan months. |
| Credit purchase | `prepaid_credit_lot` cash movement | No incurred amount; creates a credit asset. Cash paid on purchase date. | No usage estimate. |
| Credit use | `metered_call` linked to credit movement | The usage charge is incurred once; no new cash paid. | Forecast until charge is known. |
| Unused credit refund | `prepaid_credit_movement` | No usage cost; negative cash paid on refund date and reduced asset. | No usage estimate. |
| Credit expiry | `credit_expiry_loss` | Separately named incurred loss for unused paid basis; no cash paid. | No usage estimate. |
| Close rows | `plan_true_up`, `uncaptured_plan_usage`, `plan_fee_unused`, `plan_fee_remainder` | State `not_real_money`. | The amount. |
| Remote compute, external charge | the existing kinds | The charge. | The forecast when made; otherwise state `forecast_not_made`. |

Consequences:

- Over a closed plan month the estimated side adds to its allocated fee. The real side records
  an evidenced charge once on its incurred date; cash paid appears separately on its settlement
  date. The charge is reconciled to the sum of its linked month
  allocations, not duplicated into each month. A month with only an expected fee has no real
  plan charge. These are separate views and are never added (rule 2).
- A cap counts real dollars, using the high end of a pending real charge (rule 7F). A plan call
  adds no real dollars and does not consume a dollar cap (decision 8).
- A better estimate for an old row is a new linked row. The old row is kept (rules 8H and 12,
  decision 12).

The overage split is per unit: covered, billable and unresolved quantities conserve the
provider-reported quantity. A hundred units with 60 covered and 40 at a $0.10 tariff yield $4
pending overage. The bill can settle it; an unknown split stays unresolved. The route comparison
must use admission-time coverage: a plan route can be $0.20 while its $8 overage exposure makes
a $2 alternative preferable. The plan fee and overage charge are never counted twice.

**Booked real spend** sums effective `computed` and `billed` real rows only. **Prospective cap
exposure** adds bounded pending real charges and the proposed call to booked spend without
booking them as real. With $8 pending and a new call with an evidenced $5 high end under a $10 cap,
admission refuses while
booked real remains unchanged. A $5 proxy with no evidenced ceiling under a $10 cap admits
with a warning and named unresolved exposure; an evidenced $12 high end under that cap refuses.

The receipt's estimated plan-usage figure includes effective `plan_call` use rows only; it
excludes `plan_true_up`, `uncaptured_plan_usage`, `plan_fee_unused` and `plan_fee_remainder`.
The close identity includes those rows so its full estimated side equals the allocated fee.
If use is $40 and unused is $60, the receipt shows $40 and the close shows $100. The API-price
value of use is a separately labelled figure and never added to either. A zero-fee plan shows
only its API-price value, labelled free tier, with no plan-usage amount. Credit lot conservation
and incurred-versus-cash separation follow decisions 17 and 18.

## 11. Where the design frame is corrected

The design frame has items F1 to F11. Each was checked against the rules, the code and the
published plan facts.

| Item | Result | Detail |
|---|---|---|
| F1 one cost function | corrected | The frame makes service tier, context length, region, plan and account optional. Rule 9I makes them required. The contract requires all eleven and adds reasoning level and the `NOT_KNOWN` marker (decision 1). |
| F2 dated metered prices | holds, with repairs | Today a price has a date, not an instant. A single price starts at its last check. Checking again moves the start. No lookup returns a floor (dictionary P1-b, P1-c, P2-b, P4-b). The frame says 5 of 76 catalogue models carry dated prices. The packaged files hold 75 models, 1 of them with dated rows. A machine's local layer can add models and dated rows; it was not read. |
| F3 plan lane price | refined | The fee is shared by window time. Consumption weights determine capacity; separately versioned positive allocation weights spread the fee. A published not-counted kind may fit near-zero consumption but still receives a positive allocation price on a positive-fee plan (decision 16). A zero-fee plan has no plan lane price and shows only separately labelled API-price value (decision 14). |
| F4 allowance | refined | Aligned provider reading intervals yield an estimated allotment with display-rounding bounds. An API-price comparison is separate and never changes allotment. Today's code takes a median of tokens without weights (dictionary R3-b, R3-c). |
| F5 rows and month end | corrected | The frame's identity is plan call estimates + true-up + unused = fee. It leaves out the uncaptured usage of F6. Corrected: plan call estimates + true-up + uncaptured + unused = fee. The frame does not say what happens to a window that crosses the end of a month. |
| F6 uncaptured usage | holds | Added: with no reading the two parts cannot be told apart, so one remainder row. Coverage is an upper bound when the allowance is measured. |
| F7 savings | holds | Today the API-price value sits in `est_chat_usd` and is shown as the estimated figure, and `record_saving` refuses the source `plan` (dictionary M1-b, M4). |
| F8 admission | corrected | A held batch expires after its declared interval. An image or search unit gets a finite high end only with sourced count and rate bounds. Without a sourced rate, decision 15 retains `rate_not_known`, uses a catalogue-wide median proxy estimate when possible, and admits calls with a warning. With no catalogue-priced row for the unit kind, it reports only the priced subtotal and unpriced-unit count and alerts for a price. Only evidenced cap exceedance refuses a call; an estimate-only paid batch waits for approval. |
| F9 routing | holds, with one line drawn | The sites that compare or rank a plan call at zero today are listed in the build flow (pull request 17). The frame says no path returns zero for a plan token. A path that reports real dollars still shows none for a plan call, because the fee row holds the real dollars (rule 3). |
| F10 where facts live | corrected | The frame keeps readings "in state". A state file keeps the latest value only, so a month cannot be recomputed (dictionary R2, R3-a). Readings become rows. Seven settings that money code reads are not declared (dictionary S1-a). |
| F11 history | holds | Today `delete` drops the original in three flows, and overage is booked as real dollars before any bill (dictionary M1-f, M1-h). |

The published-plan schema represents multiple limits, their window kinds, model scope, published
allowances and weights when those facts are confirmed from a source. No unconfirmed provider-plan
fact is asserted here. A price depending on an unconfirmed fact is labelled estimated.

## 12. New names

These are proposed names. Pull request 24 verifies uniqueness across source, tests,
documentation, specifications and scripts before implementation.

- Tables: `call_usage`, `call_usage_quantity`, `call_usage_limit_consumption`, `usage_unit_definition`, `dated_price`,
  `dated_price_unit_rate`, `price_time_band`, `published_plan`, `published_plan_limit`,
  `plan_limit_model_scope`, `plan_consumption_weight`, `plan_fee_allocation_weight`,
  `plan_weight_accuracy`, `prepaid_credit_lot`, `prepaid_credit_movement`, `settlement_event`, `charge_settlement_allocation`,
  `plan_capacity_pool`, `plan_beneficiary_use`, `waiting_cost_schedule`, `plan_period`, `plan_limit_reading`,
  `plan_allotment_estimate`, `plan_period_close`, `batch_price_approval`, `price_source_gap`,
  `bill_line`, `bill_match`.
- Settings key: `held_plans`.
- Function, result, marker and errors: `cost_of_usage`, `UsageCost`, `NOT_KNOWN`,
  `MissingCostArgument`, `InvalidCostArgument`, `PriceCatalogUnreadable`.
- Columns: every column name in section 6 that is not an existing column.

Names that were wanted and are taken, with the name used here:

| Taken | Used for | Used here |
|---|---|---|
| `reading`, `reading_id` | another concept in the measurement module | `plan_limit_reading`, `plan_limit_reading_id` |
| `real_usd` | a key in a tool-server answer | `real_amount_usd` |
| `plan_key` | a local name with another meaning | `held_plan_key` |
| `reader_state` | tests | `reading_state` |
| `resets_at` | limit hits read from transcripts | `window_resets_at` |
| `plan_fee` | a key in the lane utilisation report | `plan_fee_charge`, `plan_fee_usd` |
| `plan_lane` | a setting key of the agent spawn gate | `plan_lane_derived` |
| `request_count` | existing names in 11 files | `grouped_request_count` |
| `record_call`, `record_saving`, `estimate_cost` | existing functions | not reused |

Reused on purpose with the same meaning: `service_tier`, `region`, `executor`, `provider`,
`model`, `requested_model`, `call_id`, `occurred_at_utc_ms`, and the reading state `no_reader`.

## 13. Could not determine

- Anything in the live home directory: which plans are held, what the readers return, which kinds
  are in the rows. It was not read.
- Which bucket label of each reader is which published limit, and whether each provider's percent
  is rounded or cut. `reader_bucket_label` and `reported_resolution` need these facts.
- Which plans have independent pools and whether comparable evidenced capacity exists for each.
- Whether a plan call made through a provider's own tool also appears in that tool's mined
  transcripts. `usage_dedup_key` is there for this case; how often it happens is not known.
- Whether one `calls` row can stand for several provider attempts, and whether a batch job is
  recorded per request or per job.
- A structured signal, per provider, that a call ran on paid overage. Today it is a phrase in one
  tool's transcripts (dictionary R5-a).
- Which money columns each rollup table carries (dictionary K2).
- Whether every image token rule has a highest possible count. If one has none, an image whose
  size is not known has no mechanical bound (section 7.1).
- Which providers expose enough complete, aligned reading intervals to fit consumption weights
  and measure weekly prediction error.
