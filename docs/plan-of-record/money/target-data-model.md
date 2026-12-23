# Money target data model

What the money data of llm-spendguard should look like so that the 13 agreed money rules hold.
It names the entities, says how many of each relate to how many of the other, lists every column
of the main rows, gives the contract of the one cost function, and shows the plan price formulas
with algebraic close checks.

- Companion documents: `data-dictionary.md` (what exists today), `build-flow.md` (the
  order of work), `decisions.md` (decided 2026-12-23).
- Code is cited as `file:line` against this worktree. Paths are relative to `src/spendguard/`.
- Every new name here was searched for in the repository and is not in use (section 12).
- "Decision N" points to `decisions.md` and was decided 2026-12-23.
- "Dictionary P1-a" and the like point to a defect in `data-dictionary.md`.

## 1. The 13 rules, in short

1. List prices come from each provider's own page. Other public price lists are checks only. A
   difference over 10% raises an alarm.
2. Every row carries real dollars and estimated dollars. The two are never added together.
3. Real dollars are money that leaves the account: API charges, plan fees, remote compute. Each is
   named.
4. A model has two prices. The metered price is the provider's API price at that time. The plan
   lane price is the month's fee divided by the month's estimated token allowance, with separate
   input and output prices. It is never zero. Readings and prices are kept by day, week and month,
   with the time of day. A price that differs by hour is applied by the hour of the call.
   - 4A. Cached input has its own plan lane price.
   - 4B. The fee is split between token types by how fast each one uses up the plan: the provider's
     published weights first, then our own measured use, then the ratio of the API prices. The
     method is recorded.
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
6. Whenever price evidence exists, there is a price labelled exact, estimated or floor. A
   complete absence of evidence has the named state in rule 7G.
7. An unknown price is estimated whenever evidence exists. A paid batch whose
   price is only estimated waits for an explicit OK.
   - 7E. Evidence, in order: our bills, our measured use, the provider's site, other public price
     lists, the closest model.
   - 7F. Caps check the high end.
   - 7G. With no dated price evidence for the model, the call still gets an estimate: the
     high-end estimate of decision 15, labelled estimated, with the basis recorded as no direct
     evidence. An uncapped call is admitted with a warning, and its row carries that estimate
     with its label and basis, never a zero or blank amount. A dollar-capped call is refused with
     a message that states the high-end estimate and names how to set a price. Decision 15.
8. A past call uses the price of its time. If that is not known, the nearest later price, marked
   "at least".
   - 8H. Real evidence replaces the floor.
9. Asking for a cost requires: metered or plan lane, provider, model, date, tokens by type.
   - 9I. Also: batch or live, service tier, context length, region, plan, account. A missing one is
     an error.
10. One catalogue. A price is entered once, with a source, and is the same on every machine.
    - 10J. A negotiated rate is stored apart and labelled.
11. Provider sites count, not only one public price list.
    - 11K. Our bills decide what we paid. The provider's site decides list prices. A difference
      stays open until it is explained.
12. History is fixed only after the fix is explained and verified. Admin keys are used only for
    reconciliation and development data.
    - 12L. Then a dry run, an explicit yes, and a correction that keeps the original.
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
   cannot be divided limit by limit: one limit carries the fee and the others only restrict. A
   reading has no count, so the allowance must be worked out from the usage we saw divided by the
   fraction that moved. We do not see all usage, so each such figure is a lower bound, and the
   largest one is the best. The fee is fixed, so its parts must be defined so that they add up to
   it.
3. **Floor.** Per call: one price lookup, no model call, one usage row with its unit rows, one
   initial money row. Per plan and month: one allocated fee share and one close; one real fee
   charge per evidenced payment, which can fund several months. Per reading: one row.
4. **Why this design.** Dated price rows and one cost function follow from the first sentence of
   line 2. The usage row with unit rows follows from the open set of units. The capacity limit,
   the largest-proof allowance and the month-end split follow from the last four sentences. No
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
- **Weight.** How fast one unit of usage uses up a plan. **Weighted unit.** Usage after weights.
- **Allowance.** How many weighted units one window of a limit allows.
- **Capacity limit.** The one limit of a plan that carries the fee.
- **Label.** Exact, estimated or floor (rule 6).
- **API-price value.** What plan usage would have cost at the metered price (rule 13).
- **Plan call.** A call served by a plan. **Metered call.** A call billed per token.

## 4. Entities and where they live

| Entity | Table or key | Store | Status |
|---|---|---|---|
| Usage row | `call_usage`, `call_usage_quantity` | ledger database | new |
| List of units | `usage_unit_definition` | shipped catalogue | new |
| Money row | `spend_events` with added columns | ledger database | extended |
| Price row | `dated_price`, `dated_price_unit_rate` | catalogue (see below) | new |
| Time band | `price_time_band` | shipped catalogue | new |
| Published plan | `published_plan` | shipped catalogue | new |
| Plan limit | `published_plan_limit`, `plan_limit_model_scope` | shipped catalogue | new |
| Weight | `plan_usage_weight` | catalogue (see below) | new |
| Held plan | entries under `held_plans` | the one settings file | new key |
| Plan month | `plan_period` | ledger database | new |
| Reading | `plan_limit_reading` | ledger database | new |
| Allowance estimate | `plan_allotment_estimate` | ledger database | new |
| Close of a plan month | `plan_period_close` | ledger database | new |
| Hold on a batch | `batch_price_approval` | ledger database | new |
| Difference between price sources | `price_source_gap` | ledger database | new |
| Bill line and its match | `bill_line`, `bill_match` | ledger database | new |
| Savings | `savings` with added `saving_id` and `saving_kind` | ledger database | extended |
| Call record | `calls` | ledger database | unchanged |
| Catalogue model | `models` | shipped catalogue | unchanged |
| Money audit and calendar locks | `spend_audit`, `ledger_locks` | ledger database | unchanged |

The catalogue has a shipped layer and a local layer today (dictionary P1, P2). In the target:

- The shipped layer holds list prices, time bands, published plans, limits, and weights that are
  published or derived from API prices. It is the same on every machine (rule 10).
- The local layer holds only what belongs to one machine or one account: negotiated rates, plan
  lane prices, measured weights, and an estimated price for a model the shipped layer lacks. It can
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
| 9 | plan fee charge row | plan month | one to many | `plan_period.fee_money_row_id` links each funded month to the one evidenced payment. A charge for a year covers twelve months. A month with no payment evidence has no fee row link. |
| 10 | published plan | limit | one to many | A limit is a term of one plan. The same wording on another tier is another row, because its allowance differs. |
| 11 | limit | model | many to many | `plan_limit_model_scope`. A limit can count some models only; a model can count against several limits. |
| 12 | usage row | limit | many to many | One plan call counts against every limit of its plan whose scope includes its model. Not stored: it follows from scope and time. |
| 13 | limit | reading | one to many | A reading reports one limit at one instant. |
| 14 | limit of a held plan | allowance estimate | one to many | Estimates are versions over time. |
| 15 | published plan, model | weight row | one to many each | A weight row is for one plan and one model. Between plans and models it is many to many. |
| 16 | lane | held plan | many to many | Over time a lane can run on a new plan, and one plan can serve more than one client tool. Today one lane per provider is asserted (`store/reference_data/lane_registry.py:116`). |
| 17 | call record | usage row | one to many | A usage row has zero or one call record: a mined turn has none. Whether one `calls` row can stand for several provider attempts: could not determine. |
| 18 | usage row | unit quantity | one to many | A quantity is a part of one usage row. |
| 19 | usage row | money row | one to many | Every usage row has at least one money row. Paid overage and corrections can add rows. A call-kind money row has exactly one usage row; fee and close rows have none. The link is `spend_events.usage_id` to `call_usage.usage_id`. |
| 20 | bill line | money row | many to many | `bill_match`. One bill line can cover many rows, and one row can be paid by two lines. |
| 21 | plan month | close | one to zero or one | A plan month is closed once. A later fix is a correction row, not a second close. |
| 22 | plan month | window | many to many | A window can cross the end of a plan month. Not stored: computed from reset times. |
| 23 | batch signature | hold | one to many | A hold can exist before submission, and an expired hold can be requested again. Each hold names zero or one submitted `batch_jobs` row; a batch job can have zero or many approval versions. |
| 24 | price row | price difference | one to many | Each check of a price against another source is its own row. |
| 25 | price row | money row | one to many | A call-kind money row cites at most one price row through `spend_events.price_version_id`. One price row prices many money rows over its life. |
| 26 | plan month | money row | one to many for call and close rows | A call or close money row names at most one plan month through `spend_events.plan_period_id`. A fee charge row names no single month: its funded months link back through `plan_period.fee_money_row_id`. |
| 27 | plan month | usage row | one to many | A plan call's usage row names its plan month through `call_usage.plan_period_id`; the field is empty on metered usage. A plan month collects many usage rows. |
| 28 | unit definition | unit quantity, unit rate | one to many each | A quantity or rate names one unit from `usage_unit_definition`. A unit appears on many quantity and rate rows. |
| 29 | allowance estimate | close | one to many | A close cites the one allowance version it used. One version can close many plan months. |
| 30 | money row | audit row | one to many | `spend_audit.event_id` names zero or one extant `spend_events.id` after a legacy deletion; a money row has zero or many audit entries. New deletions are retired by pull request 22. |
| 31 | savings row | other table | no stored reference | `savings` has its own key and day; its project and source are dimensions, not foreign keys. |
| 32 | calendar lock row | other table | no stored reference | `ledger_locks` is keyed by accounting period; it is not a plan-month close. |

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
| `usage_identity_state` | text, required | `resolved`, `possible_duplicate` or `superseded`. A `possible_duplicate` row is kept but held out of every total and receipt until adjudicated; its open state fails reconciled coverage. |
| `possible_duplicate_of_usage_id` | whole number | The row of the pair that counts: the candidate with the stronger identity, a provider request id. Empty for a resolved row. |
| `initial_money_row_id` | whole number, required, foreign key | The first money row of this usage row. Enforces the usage-to-money direction at commit (section 5). |
| `occurred_at_utc_ms` | whole number, required | When the provider served the usage. The price is looked up at this instant. |
| `provider` | text, required | The provider that served. |
| `model` | text, required | The model that served. |
| `requested_model` | text | The model asked for, when it differs. |
| `account_key` | text, required | The paying account, or `not_known`. |
| `held_plan_key` | text | Required for a plan call, empty otherwise. `not_known` when the lane's plan is not declared. |
| `plan_period_id` | whole number | The plan month of a plan call. |
| `executor` | text | The lane or client that ran it. Same meaning as `calls.executor`. |
| `service_tier` | text, required | The provider's tier or speed option, or `not_known`. |
| `context_length_tokens` | whole number | The input size that decides the provider's context price band. Empty means not known. |
| `region` | text, required | The provider's region or residency class, or `not_known`. |
| `grouped_request_count` | whole number, required | Always 1. Retained as an explicit assertion that a batch row never groups requests. |
| `call_id` | text | The `calls.id` value, when there is one. |
| `recorded_at_utc_ms` | whole number | When the row was written. |

Capture checks possible matches across source-local keys before a second row commits. When
evidence establishes identity, the provider-id row is kept; the other usage and money rows are
superseded by linked reversals, and every link moves to the kept row. When identity evidence
conflicts or is incomplete, the pair commits as a possible duplicate: the row with the stronger
identity, a provider request id, counts, and the other row is kept, marked
`possible_duplicate` of the first, and reported as an open identity gap. A possible-duplicate
pair counts once in every total and every receipt from the moment it is detected.
`usage_identity_state` carries the constraint: no total and no receipt sums a row in state
`possible_duplicate`, so the marked row is held out of all totals until adjudication either
merges it or releases it as a distinct call. Reconciled totals exclude the disputed amount and
fail coverage until an agentic identity decision resolves it; they never silently count both
candidates as separate calls. A negative decision marks both resolved and includes both. This
decision uses the complete capture evidence, not a timestamp or quantity equality rule.

### 6.2 Unit quantity: `call_usage_quantity`

| Column | Type | Meaning |
|---|---|---|
| `usage_id` | whole number | The usage row. |
| `usage_unit` | text | A unit from `usage_unit_definition`. |
| `quantity` | whole number or empty | Empty means not known. Never 0 as a stand-in (rule 5). |
| `quantity_basis` | text | `reported` by the provider, `estimated` by spendguard, or `not_known`. |
| `published_not_counted` | text | `yes` when the provider publishes this token type as not counted against the plan, `no` otherwise; empty on metered rows (decision 16). |
| `applied_weight` | decimal | The weight actually applied to this unit on a plan call; 1.0 means the plan's ordinary rate for the unit's direction. Empty on metered rows (decision 16). |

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
| `entry_kind` | text | `metered_call`, `plan_call`, `overage_charge`, `plan_fee_charge`, `plan_true_up`, `uncaptured_plan_usage`, `plan_fee_unused`, `plan_fee_remainder`, and the existing kinds for remote compute and external charges. |
| `real_amount_usd` | money | Real dollars. Present only when the state is `billed` or `computed`. |
| `real_amount_state` | text | `billed`: proved by an invoice line or recorded payment. `computed`: an exact price times reported usage, not yet matched to a bill (decision 2). `pending`: real money is expected and the amount is not known yet. `covered_by_plan_fee`: no amount, the plan's fee charge row carries it when payment is proved. `not_real_money`: the row is an estimate only. |
| `estimated_amount_usd` | money | Estimated dollars. |
| `estimated_amount_state` | text | `priced`: an amount is present. `quantity_not_known`: the usage has no count. `free_tier`: the plan has a zero fee, so there is no plan lane price and no plan call amount; the tokens are recorded and the use is shown only as value at API prices (decision 14). `forecast_not_made`: a known real external charge had no prior forecast. `apportioned_to_plan_months`: a fee charge row funds the allocations of its plan months. None of these absent-amount states writes zero as a substitute. With no dated price evidence for the model the state is `priced`: decision 15 gives every call a high-end estimate labelled estimated with the basis recorded as no direct evidence. |
| `estimate_label` | text | `exact`, `estimated` or `floor` (rule 6). It is the label of the price. |
| `estimate_low_usd`, `estimate_high_usd` | money | The range of the estimate. |
| `estimate_method` | text | How the estimate was made (section 7). |
| `price_version_id` | whole number | The price row that was used. |
| `usage_id` | whole number, foreign key | References `call_usage.usage_id`. Required for every call-kind money row; empty on fee, close, remote-compute and other non-call rows. |
| `held_plan_key`, `plan_period_id` | text, whole number | The plan and the plan month, on plan rows. |
| `api_price_value_usd` | money | On a plan call: what the same usage would have cost at the metered price at that instant (rule 13). |
| `api_price_value_label` | text | The label of that figure. |
| `payment_evidence_id` | text | On a real `plan_fee_charge`: the canonical charge identity resolved from invoice-line or recorded-payment evidence. Unique among fee rows; absent from expected fees. |

Rules for the money row:

- Each side holds an amount or a named state. A side is never empty without a reason, and never 0
  as a stand-in.
- No reader adds `real_amount_usd` to `estimated_amount_usd`, or either to `api_price_value_usd`
  (rules 2 and 13).
- `calls.cost` stays what it is: real metered dollars. Caps per intent sum it
  (`store/call_corpus/calls.py:985-1008`), so an estimated plan cost must never be written there.
- The older column `est_chat_usd` holds the API-price value today (dictionary M1-b). Old rows keep
  it and are not rewritten. New rows carry that figure in `api_price_value_usd`.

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
| `price_method` | text | For an estimate, the evidence used, in the order of rule 7E: `own_bill`, `own_measured_use`, `provider_page`, `public_price_list`, `closest_model`; or `no_direct_evidence`, the high-end estimate of decision 15 when no dated price evidence exists for the model. For a plan lane price: `published_allowance`, `measured_high_end`, `api_price_policy`, `closest_plan`, `configured_initial` or `zero_weight_call_floor` (a token type the provider publishes as not counted, priced at the plan's ordinary rate for its direction, decision 16). An API policy is never labelled as capacity evidence. |
| `price_source_url` | text | Where the price was read. On a `metered_list` row labelled exact: the provider's own page. |
| `source_read_on` | date | When it was read. Reading it again changes this date and nothing else. |
| `source_confirmed_on` | date | When a person re-read the provider's own page. Empty means not confirmed. |
| `entered_by` | text | The release, command or job that wrote the row. |
| `account_key` | text | On `negotiated` rows. |
| `held_plan_key`, `plan_period_id`, `allotment_estimate_id` | text, whole numbers | On `plan_lane_derived` rows. |
| `supersedes_price_version_id` | whole number | The row this one replaces. Rows are never edited. |
| `recorded_at_utc_ms` | whole number | When the row was written. |

Two rows with the same key (kind, provider, model, usage kind, tier, context band, region, time
band, account or plan) must not overlap in time, unless one supersedes the other.

List-price provenance is measured per shipped model: a price counts as provider-sourced only
when its row names the provider's own page. A check against any other public price list is
recorded in `price_source_gap` and never counts toward that coverage (rule 1). The build-flow
gate for list prices tests this coverage, not the number of sources compared.

### 6.5 Unit rate: `dated_price_unit_rate`

| Column | Type | Meaning |
|---|---|---|
| `price_version_id` | whole number | The price row. |
| `usage_unit` | text | A unit from the unit list. On a plan lane row: the single unit `weighted_unit`. |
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
| `source_confirmed_on` | date | When a person re-read the provider's own page. Empty means not confirmed. A price that depends on an unconfirmed fact is labelled estimated. |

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

### 6.8 Plan month: `plan_period`

| Column | Type | Meaning |
|---|---|---|
| `plan_period_id` | whole number, key | |
| `held_plan_key` | text | |
| `published_plan_key` | text | The published plan; the version is the row in force at `period_start_utc_ms`. |
| `period_start_utc_ms`, `period_end_utc_ms` | whole numbers | From one billing day to the next. |
| `plan_fee_usd` | money | The evidenced fee allocated to this month in whole nano-dollars. Before evidence, the declared expected share, labelled estimated. The last month of a multi-month payment takes the division remainder. |
| `fee_source` | text | `expected` from settings, `invoice_line` or `recorded_payment`. Only the latter two support real dollars. |
| `fee_money_row_id` | text | The evidenced `plan_fee_charge` row's `spend_events.id`; empty while the fee is only expected. |
| `period_state` | text | `open`, `closing` (ended, waiting for a window to end) or `closed`. |
| `recorded_at_utc_ms` | whole number | When the row was written. |

Only a declared held plan opens a `plan_period`. Opening a plan month posts no real charge: a
plan month accounts for a share of a charge, it never is one. A real `plan_fee_charge` row is
written only for a charge supported by an imported invoice line or recorded payment — exactly
one row per charge identity (section 8.4). On a
monthly term one payment covers one plan month. On a longer term one payment covers several
plan months; the later months carry only their estimated-side allocation
  (`apportioned_to_plan_months`), never a second real charge. Before payment evidence, the month
  carries only an expected fee on the estimated side. An undeclared lane's
usage still has a linked money row with a labelled estimate and `held_plan_key = not_known`;
its `plan_period_id` is empty until a held plan is declared and evidence supports allocation.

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

`plan_usage_weight`:

| Column | Type | Meaning |
|---|---|---|
| `published_plan_key`, `model`, `usage_unit` | text | What the weight is for. |
| `service_tier` | text | A tier, or `any`. |
| `context_min_tokens`, `context_max_tokens` | whole numbers | The context band; the unique key uses explicit `any` sentinels for absent bounds. |
| `time_band_id` | whole number | The time band, or an explicit `any` sentinel in the unique key for all hours. |
| `weight_per_unit` | decimal | Weighted units per unit of usage. |
| `weight_method` | text | `published`, `measured` or `api_price_ratio`: the order of rule 4B. |
| `published_not_counted` | text | `yes` when the provider publishes this token type as not counted against the plan (decision 16). `weight_per_unit` then holds the applied weight as a dated catalogue value, where 1.0 means the plan's ordinary rate for the direction. It carries an effective date and a source, is changed only through this one catalogue table with history kept, and a change re-prices earlier rows only under the correction rule (decision 12); the month-end true-up absorbs the difference meanwhile. |
| effective and source columns | | As for `published_plan_limit`. |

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
| `recorded_at_utc_ms` | whole number | When the row was written. |

Every reading is kept. Rule 4 asks for readings by day, week and month with the time of day.
Readings are stored by instant, so each of these can be read out.

### 6.11 Supporting rows

- `plan_allotment_estimate`: `allotment_estimate_id`, `held_plan_key`, `plan_limit_key`,
  `allotment_version`, `allowance_units` (evidence-based weighted units per window),
  `pricing_allowance_units` (the positive denominator used for pricing), `allotment_method`
  (`published_allowance`, `measured_high_end`, `closest_plan`, `configured_initial`),
  `pricing_allowance_method` (`evidence` or `api_price_policy`),
  `evidence_seen_units`, `evidence_fraction_used`, `evidence_window_count`, `is_capacity_limit`,
  `effective_from_utc_ms`, `recorded_at_utc_ms`.
- `plan_period_close`: `plan_period_id`, `allotment_estimate_id`, `plan_fee_usd`,
  `plan_call_estimates_usd`, `true_up_usd`, `uncaptured_usd`, `unused_usd`,
  `remainder_unsplit_usd`, `identity_residual_nano` (must be 0), `seen_units`, `capture_coverage`,
  `coverage_is_upper_bound`, `fee_evidence_state` (`expected` or `evidenced`),
  `close_evidence_state` (`resolved`, `no_reading` or
  `rolling_unresolved`), `closed_at_utc_ms`.
- `batch_price_approval`: `approval_id`, `batch_signature`, `batch_id` (empty until submission),
  `provider`, `model`,
  `approved_high_usd` (the high end that was shown), `estimate_method`, `price_approval_state`
  (`waiting`, `approved`, `refused`, `expired`), `requested_at_utc_ms`, `decided_at_utc_ms`,
  `expires_at_utc_ms`, and who decided. An approval binds the high end that was shown and the
  caps it was checked against; an approval request whose high end exceeds a cap is recorded
  `refused`. Submission re-checks the current high end against every cap at submission time, so
  an approval alone is never a pass. The build-flow gate tests that a held batch whose high end
  exceeds a cap cannot submit.
- `price_source_gap`: `price_source_gap_id`, `price_version_id`, `usage_unit`,
  `other_source_name`, `other_usd_per_million`, `gap_fraction`, `alarm_raised`, `gap_state`
  (`open`, `explained`), the explanation, `recorded_at_utc_ms`.
- `bill_line`: `bill_line_id`, `provider`, `account_key`, `bill_period_start_utc_ms`,
  `bill_period_end_utc_ms`, billed description, amount, currency, source and import instant.
- `bill_match`: `bill_line_id`, `money_row_id` (the text `spend_events.id`), `matched_usd`, and whether the match is open or
  explained. For one bill line the matched rows sum to the line's amount; what is left is an
  open gap until explained, and a wrong `matched_usd` is a difference, not a rounding note. The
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
| `call_usage` | `call_id, usage_id` | N | new | Call-to-usage and per-call tie |
| `call_usage` | `provider, occurred_at_utc_ms, usage_id` | N | new | Provider and day tie; time-range capture |
| `call_usage` | `plan_period_id, occurred_at_utc_ms, usage_id` | N | new | Plan-month tie and close |
| `call_usage_quantity` | `usage_id, usage_unit` | U | new | Recompute each usage row; reject duplicate unit |
| `call_usage_quantity` | `usage_unit, usage_id` | N | new | Unit totals for allowance estimate |
| `call_usage_quantity` | `published_not_counted, usage_id` | N | new | Decision-16 audit: rows with a published not-counted token type carry the note and the applied weight (gate of pull request 16) |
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
| `spend_events` | `day, entry_kind, usage_id` | N | new | Receipt and day tie |
| `dated_price` | `price_version_id` | U | new | Row identity and stamped-rate resolution |
| `dated_price` | `price_kind, provider, model, usage_kind, service_tier, region, effective_from_utc_ms` | N | new | Price lookup at call instant; filter context, time band and end instant |
| `dated_price` | `account_key, provider, model, effective_from_utc_ms` | N | new | Negotiated price at instant |
| `dated_price` | `held_plan_key, plan_period_id, effective_from_utc_ms` | N | new | Plan lane price at instant and close |
| `dated_price_unit_rate` | `price_version_id, usage_unit` | U | new | Fetch all unit rates for chosen price |
| `price_time_band` | `time_band_id` | U | new | Band identity |
| `price_time_band` | `provider, effective_from_utc_ms` | N | new | Applicable bands at call instant |
| `published_plan` | `published_plan_key, effective_from_utc_ms` | U | new | Held-plan resolution; one version per terms change under a stable key |
| `published_plan` | `provider, effective_from_utc_ms` | N | new | Published plan at period start |
| `published_plan_limit` | `plan_limit_key, effective_from_utc_ms` | U | new | Reading-to-limit resolution; a dated promotion under the same key |
| `published_plan_limit` | `published_plan_key, effective_from_utc_ms` | N | new | Applicable limits at period start |
| `plan_limit_model_scope` | `plan_limit_key, limit_effective_from_utc_ms, model` | U | new | Versioned membership and duplicate prevention |
| `plan_limit_model_scope` | `model, plan_limit_key, limit_effective_from_utc_ms` | N | new | Limits a served model consumes at an instant |
| `plan_usage_weight` | `published_plan_key, model, usage_unit, service_tier, context_min_tokens, context_max_tokens, time_band_id, effective_from_utc_ms` | U | new | One version per weight key; null dimensions normalized to explicit `any` values |
| `plan_usage_weight` | `published_plan_key, model, effective_from_utc_ms` | N | new | Applicable weights for call at instant |
| `plan_period` | `plan_period_id` | U | new | Period identity and fee-row resolution |
| `plan_period` | `held_plan_key, period_start_utc_ms` | U | new | Idempotent period open; plan month lookup |
| `plan_period` | `fee_money_row_id, period_start_utc_ms` | N | new | One evidenced fee row to many funded months |
| `plan_period` | `period_state, period_end_utc_ms` | N | new | Due plan-month close |
| `plan_limit_reading` | `plan_limit_reading_id` | U | new | Reading identity |
| `plan_limit_reading` | `held_plan_key, plan_limit_key, read_at_utc_ms` | N | new | Window evidence and allowance |
| `plan_limit_reading` | `held_plan_key, reader_bucket_label, read_at_utc_ms` | N | new | Unmatched-bucket report |
| `plan_allotment_estimate` | `allotment_estimate_id` | U | new | Price-version and close evidence |
| `plan_allotment_estimate` | `held_plan_key, plan_limit_key, effective_from_utc_ms` | N | new | Allowance version at instant |
| `plan_period_close` | `plan_period_id` | U | new | Idempotent close and identity check |
| `batch_price_approval` | `approval_id` | U | new | Hold identity |
| `batch_price_approval` | `batch_signature, price_approval_state, requested_at_utc_ms` | N | new | Find current approval for a batch |
| `batch_price_approval` | `batch_id, approval_id` | N | new | Submitted batch to approval history; empty while waiting |
| `batch_price_approval` | `price_approval_state, expires_at_utc_ms` | N | new | Expire waiting holds |
| `price_source_gap` | `price_source_gap_id` | U | new | Gap identity |
| `price_source_gap` | `price_version_id, gap_state` | N | new | Open gaps for a price version |
| `price_source_gap` | `gap_state, alarm_raised` | N | new | Alarm queue |
| `bill_line` | `bill_line_id` | U | new | Bill identity and match |
| `bill_line` | `provider, account_key, bill_period_start_utc_ms` | N | new | Bill-month reconciliation |
| `bill_match` | `bill_line_id, money_row_id` | U | new | Bill-to-money resolution; duplicate prevention |
| `bill_match` | `money_row_id, bill_line_id` | N | new | Money-to-bill resolution |
| `savings` | `saving_id` | U | new | Savings identity and corrections |
| `savings` | `day` | N | today | Existing daily savings report |
| `savings` | `saving_kind, day` | N | new | Savings by kind in receipt |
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
| `decisions` | `decision_id` | `(call_id, decision_id)`, `(day, project)` | Each decision names zero or one `calls.id`; a call has zero or many decisions. |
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

## 7. The one cost function

One function answers "what does this usage cost". Every other price function calls it.

```python
cost_of_usage(
    *,
    usage_kind,      # "realtime_metered", "batch_metered" or "subscription_lane"
    provider,        # the provider that served
    model,           # the model that served
    at,              # the instant served, with a time zone; or a day, when only the day is known
    quantities,      # {usage unit: whole number, zero or more}
    service_tier,    # the provider's tier, or NOT_KNOWN
    context_length,  # the input tokens that decide the context band, or NOT_KNOWN
    region,          # the provider's region, or NOT_KNOWN
    held_plan,       # a held plan key or NOT_KNOWN for a plan call; None for a metered call
    account,         # the paying account key, or NOT_KNOWN
) -> UsageCost
```

### 7.1 Arguments

- All ten are named and none has a default. Rule 9 lists the first five. Rule 9I lists the rest:
  batch or live is part of `usage_kind`; then service tier, context length, region, plan, account.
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
- `at` is an instant. When only the day is known, the caller passes the day. The result is then
  exact only if one price covers that whole day.

### 7.2 Result: `UsageCost`

| Field | Meaning |
|---|---|
| `amount_usd` | The best single figure, as a decimal when rate evidence and a quantity or sourced quantity estimate exist; otherwise empty, never zero as a placeholder. |
| `label` | `exact`, `estimated` or `floor`. With no dated price evidence for the model the label is `estimated` and the basis records no direct evidence (decision 15). A missing quantity is separately named `quantity_not_known` on the money row. |
| `low_usd`, `high_usd` | The range. `high_usd` is finite when sourced rates and finite quantity bounds cover every unit (see below). It is empty when a unit has no rate evidence or no finite count bound; the missing rate or bound is named, never treated as a silent pass. |
| `method` | One word from a fixed list, given below. |
| `basis` | The price rows and sources used. With no dated price evidence for the model: no direct evidence, with the source that supplied the rate (decision 15). |
| `weighted_units` | For a plan call: the usage after weights. Empty for a metered call. |

| Label | When | `low_usd` | `high_usd` |
|---|---|---|---|
| `exact` | A price row covers the instant, every argument is known, and every unit has a listed rate. | the amount | the amount |
| `estimated` | Every other case that is not a floor. | A lower bound when known; empty when no finite quantity lower bound is known. | The high end when a finite rate and quantity bound exist. |
| `floor` | The instant is before the model's first price row. The nearest later row is used (rule 8). | the amount | The provider's highest rate, as below. |

The high end is worked out from sourced rates and bounds after any closest-model selection has
been judged and recorded by a model:

- Metered call: each quantity times the highest rate for that unit among the provider's price rows
  in force at the instant. If none is in force, its nearest later rows. When no dated price
  evidence exists for the model, the rate is the first of these that exists (decision 15): the
  same model's rate from any other dated source; the highest dated rate for the same provider,
  direction and row kind on that date; the highest dated rate in the catalogue for that direction
  and row kind on that date. If no catalogue row prices the unit at all — today
  the shipped rates cover tokens only, so an image or a search call has none (dictionary P1) —
  the rate is sought in the evidence order of rule 7E: our bills, our measured use, the
  provider's site, other public price lists, the closest model. The highest rate that order
  yields for the unit is the high end. When even that yields nothing, the high end is empty.
- Plan call: a positive, labelled estimate from the pricing denominator in section 8.2. An
  API-price policy adjustment does not prove an upper bound on provider capacity or cost.

Caps check `high_usd` (rule 7F). Every call gets an estimate with a label and a recorded basis
(decision 15). When no dated price evidence exists for the model, the estimate is a high-end
estimate labelled `estimated` with the basis recorded as no direct evidence, taken from the first
source that exists in the order above. Not under a dollar cap: the call is admitted with a
warning, and its row carries that estimate with its label and basis; the amount is never zero and
never blank. Under a dollar cap: the call is refused, and the refusal states the high-end
estimate and names how to set a price. Admitting a capped call because the high-end estimate fits
inside the cap is not enabled; that would need a new owner ruling. When a dated price is learned
later, the row is re-priced under the correction rule (decision 12). Where the token count itself
is unknown, the `quantity_not_known` rule still governs. When no finite high end exists at all, a
dollar-capped call is refused
before spend with a message naming the missing unit and how to set its price or count bound. A
paid batch with no
finite high end remains waiting for evidence and approval; approval cannot waive a dollar cap
whose bound is unknown.

### 7.3 How a metered price is found

1. A `negotiated` row for the account that covers the instant. Label exact. Method
   `negotiated_row`.
2. A `metered_list` row that covers the instant and matches tier, context band, region and time
   band. Label exact. Method `dated_price_row`.
3. No row covers the instant, and a later one exists: the nearest later row. Label floor. Method
   `nearest_later_row`.
4. An estimated row recorded for the model. Label estimated. Method: that row's `price_method`.
5. No dated price evidence for the model: the high-end estimate of decision 15. Label
   estimated. Method `no_direct_evidence`. The rate is the first of these that exists: the same
   model's rate from any other dated source; the highest dated rate for the same provider,
   direction and row kind on that date; the highest dated rate in the catalogue for that
   direction and row kind on that date. The amount equals the high end, and the basis records no
   direct evidence with the source used. If no rate or
   count bound exists anywhere in the evidence order, the high end is empty and the missing rate
   or bound is named.

After step 5 a background job records one estimated row for the model, using the evidence order of
rule 7E. "The closest model" is judged by a model, once, and recorded. It is never decided by
matching names. Later calls then use step 4. The copy of a public price list on the machine is
evidence for such an estimate only. It is never the price of a model that has a shipped row
(dictionary P3-a).

An estimated row is provisional. Whenever evidence of a higher rank in the order of rule 7E
arrives, the estimate is worked out again from all the evidence at hand, and a new row supersedes
the old one; the old row is kept (rule 8H). A bill line that bears on the model is the
first-ranked evidence, so importing a bill triggers this re-derivation even though the bill
arrives after the estimate was made. The build-flow gate tests reconsideration on bill arrival,
not only reuse of the existing estimated row.

A unit with no rate on the chosen row is priced by a recorded fraction of another rate
(`rate_basis` is `derived`) or by the provider's highest rate. The result is then estimated. It is
never silently the input rate (dictionary P4-d).

An argument passed as `NOT_KNOWN`: every row that could apply is priced. The highest gives
`high_usd` and the lowest gives `low_usd`. The amount uses the row for the standard tier and the
default region. The label is estimated unless all of them give the same amount.

A plan call is priced as in section 8.

### 7.4 Errors

| Error | When |
|---|---|
| `MissingCostArgument` | One of the ten arguments was left out or is empty: no provider, no model, no quantities. The error names the argument. |
| `InvalidCostArgument` | A value outside what is allowed: a kind that is not one of the three; a unit not in the unit list; a quantity that is negative or not a whole number; an instant without a time zone; a plan given for a metered call, or `None` for a plan call; a held plan key that settings do not declare. |
| `PriceCatalogUnreadable` | The catalogue or the ledger database cannot be read. The function does not guess. |

Never a cost-function error: an unknown model, an unknown provider, no price row, no rate for a
unit, a plan with no reading. Available evidence returns an estimate; no dated price evidence for
the model returns the high-end estimate of decision 15, labelled estimated with the basis
recorded as no direct evidence. Admission then applies the cap rule above.

### 7.5 What the function promises

- No model call and one lookup.
- The same answer on every machine for a list price (rule 10).
- The price of a weighted unit and of every counted plan-call unit is positive for every plan
  with a positive fee (rule 4). A token type the provider publishes as not counted against the
  plan is priced at the plan's ordinary rate for its direction (decision 16): the applied weight
  is 1.0, so no plan lane token price and no plan call amount
  is zero, and the month-end true-up absorbs the difference. Each such call row records that the
  provider publishes the token type as not counted and the weight actually applied. The applied
  weight is a dated catalogue value per plan and token type, with an effective date and a source,
  changed only through the one catalogue door with history kept; changing it re-prices earlier
  rows only under the correction rule (decision 12). A price made under this
  rule is labelled `estimated` with method `zero_weight_call_floor`. It is an allocation
  estimate, not a new real charge or an assertion that the provider counted the units. Any
  unpublished zero weight is a data error. A plan with a zero fee has no plan lane price
  (decision 14): its calls record their tokens, no plan token price and no plan call amount is
  written, never zero, and its use is shown only as value at API prices, labelled free tier.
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
w        the weight of one unit of usage      (plan_usage_weight: model, unit, tier,
                                               context band, time band, date)
u(c)     = the sum over the units of call c of  quantity x w      weighted units of the call
a(v)     the pricing denominator per window    (plan_allotment_estimate.pricing_allowance_units)
p(k,v)   = f(k) / a(v)                        the plan lane price of one weighted unit
e(c)     = u(c) x p(k,v)                      the estimated dollars of plan call c
```

- The plan lane price of one token of a type is `w x p(k,v)`. Fresh input, cached input and output
  each have their own weight, so each has its own price (rules 4 and 4A).
- `p(k,v)` is stored as a `plan_lane_derived` price row with the one unit `weighted_unit`. The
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
- `a(v)` is `pricing_allowance_units`, required positive and finite. Its evidence-based source
  and any API-price policy adjustment are stored separately. A missing or nonpositive denominator
  is a data error; a held plan cannot be declared without a sourced provisional allowance.
- `f(k)` is above zero and `a(v)` is positive and finite, so `p(k,v)` is never zero. The plan
  lane price of a token type is `w x p(k,v)`, so it is above zero for every unit whose weight is
  positive. A token type the provider publishes as not counted against the plan is priced at the
  plan's ordinary rate for its direction (decision 16): its applied weight is 1.0, so every plan
  lane token price and every plan call amount is above zero, and the month-end true-up absorbs
  the difference. The applied weight is a dated catalogue value per plan and token type, with an
  effective date and a source, changed only through the one catalogue door with history kept;
  changing it re-prices earlier rows only under the correction rule (decision 12).
- Price rows are dated and found by instant, and a plan's limits come in windows of hours, a week
  or a month. So a plan lane price can be read out by day, by week and by month (rule 4).

The capacity limit is the limit that counts all models and allows the fewest weighted units per
plan month: allowance times `D / L`. When that cannot be told, it is the limit with the longest
window. The other limits restrict use and carry no fee.

### 8.2 Allowance (F4)

For each ended window `k` of a limit:

```
U(k)     the weighted units spendguard saw in window k
g(k)     the fraction used at the last reading of window k
s        the step of the provider's display   (reported_resolution)
proof(k) = U(k) / min(1, g(k) + s)
```

Usage that spendguard did not see makes `U(k)` too small. So `proof(k)` is a figure the real
allowance cannot be below. The allowance is taken in this order:

1. The published allowance, when the provider publishes one in weighted units and the fact is
   confirmed. Method `published_allowance`.
2. Otherwise the largest `proof(k)` among the windows of the evidence span whose fraction moved at
   least a set minimum. If no window moved that much: all seen units divided by all fractions.
   Method `measured_high_end`.
3. With no reading and no published allowance: the evidence of the closest published plan of the
   same provider, scaled by its published multiple; failing that, a configured positive initial
   estimate with its evidence and source. These are estimates, never capacity proofs.
4. Separately calculate the API-price policy denominator when every equivalent API unit has a
   sourced positive rate: `f(k)` times the largest weight divided by its API rate. Use the greater
   of this policy denominator and the evidence-based allowance for `pricing_allowance_units`.
   Record `api_price_policy` when it changes the denominator. If any equivalent API rate is
   unavailable, the policy comparison is unavailable; use the evidence-based allowance and
   report the missing comparison. No API-price policy calculation proves provider capacity.

- The allowance is always labelled estimated.
- A changed figure is a new version. Old versions are kept.
- The minimum movement, the evidence span and the 10% alarm of rule 1 are settings, not literals.
- The evidence span never crosses a change of the published limit, such as a dated promotion.
- A measured proof using complete window evidence is a lower bound; a closest-plan or configured
  estimate and the API-price policy denominator are not. The plan lane price is therefore a
  labelled estimate, not a proven upper bound. New evidence can raise or lower it, with a dated
  version and linked corrections. Admission checks plan limits separately from this price.

### 8.3 Rows and month end (F5)

During the plan month, each plan call gets a money row: real side `covered_by_plan_fee`, estimated
side `e(c)` at the version in force at the call. A plan with a zero fee is excepted: it has no
plan lane price, so its calls record their tokens and the value at API prices labelled free tier,
and the fee identity below is not computed for it (decision 14).

When the plan month and its last window have ended, the plan month is closed with the closing
allowance `a*`. `a*` is never smaller than the weighted units seen in any one window. If a
published allowance is smaller than what was seen, the close uses what was seen and records the
contradiction: the weights are wrong or usage was counted twice.

```
e*(c)          = u(c) x f(k) / a*                      the call at the closing allowance
captured(k)    = the sum of e*(c) over the calls in window k
used(k)        = the larger of  f(k) x g(k)  and  captured(k)
uncaptured(k)  = used(k) - captured(k)
unused(k)      = f(k) - used(k)
```

Each of the three parts is zero or more, and `captured(k) + uncaptured(k) + unused(k) = f(k)`.

A plan month takes a share of each window: the fee it gave the window, divided by `f(k)`. For a
window wholly inside the plan month the share is 1. A window that crosses the end of a plan month
is divided between the two plan months by time (decision 4).

```
captured_M     = the sum over windows of  share x captured(k)
uncaptured_M   = the sum over windows of  share x uncaptured(k)
unused_M       = the sum over windows of  share x unused(k)
                 + the fee share of any time that no window covered
true_up        = captured_M - the sum of e(c) of the plan calls dated in the plan month
```

Month-end identity:

```
(plan call estimates as first written) + true_up + uncaptured_M + unused_M  =  F
```

It holds because the shares of a plan month add up to its fee. When evidence resolves the split,
the close writes `plan_true_up`, `uncaptured_plan_usage` and `plan_fee_unused` rows. When the
split is unresolved, it writes `plan_true_up` and one `plan_fee_remainder` row in place of the
two unproved parts. Intermediate calculations retain precision. The final close component takes
the nano-dollar rounding remainder so stored components sum exactly to the month fee. The close
stores the residual of the identity, which must be 0 nano-dollars. An expected fee can close the
estimated side with `fee_evidence_state = expected`; later payment evidence adds linked
corrections under decision 12 and does not silently turn the original into a proved payment.

- **Capture coverage** = seen weighted units divided by independently evidenced used weighted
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
  source that resolves the temporal split adds linked corrections and changes the evidence
  state only after real-reader validation.

### 8.4 Real side of a plan

The real dollars of a plan are its evidenced charges, dated to the invoice line or recorded
payment: exactly one `plan_fee_charge` row per charge identity, no more. Evidence is an
imported invoice line or a recorded payment. Their source IDs are retained, but an invoice and
a payment for the same charge resolve to one stable `payment_evidence_id` before insertion.
When source IDs do not establish that identity, an agentic review of the complete evidence
must resolve it; an ambiguous second item remains open and creates no second real row.
Opening a period from settings creates only an expected estimated fee. On a longer term one
charge covers several months: divide its integer nano-dollars by the number of covered months
and give the last month the remainder. Each month holds one estimated allocation; no later
month creates another real row. The allocations sum exactly to the evidenced payment.

## 9. Algebraic close check

For a capacity window crossing two plan months, allocate its captured, uncaptured and unused
components in proportion to the fee each month contributed to the window. Reprice the calls at
the closing allowance. The true-up in a month is its allocated captured component less the
estimates first written for calls dated in that month. Across the two months, those corrections
cancel any timing shift. For each month, the stored `identity_residual_nano` is the fee less the
sum of call estimates, true-up, uncaptured and unused or unsplit remainder. It must equal zero.

## 10. What each row shows

| Row | `entry_kind` | Real side | Estimated side |
|---|---|---|---|
| Metered call, exact price | `metered_call` | The amount, state `computed`. `billed` once a bill line proves it. | The same computation: our forecast of the charge. Label exact. |
| Metered call, estimated price | `metered_call` | State `pending`. | The best estimate, with label and range. |
| Plan call | `plan_call` | State `covered_by_plan_fee`. | Weighted units times the plan lane price. |
| Plan call on a zero-fee plan | `plan_call` | State `not_real_money`. | State `free_tier`: no plan lane price and no plan call amount (decision 14); the tokens are recorded and the use is shown only as value at API prices, labelled free tier. |
| Paid overage | `overage_charge` | `pending` until a bill line proves it (rule 5D), then `billed`. | Until billed: the best estimate of the charge. The part the plan covered is on its own `plan_call` row. |
| Plan fee | `plan_fee_charge` | The charge only with invoice-line or recorded-payment evidence; no real row exists for an expected fee alone. | State `apportioned_to_plan_months`: the used and unused parts are the rows of its plan months. |
| Close rows | `plan_true_up`, `uncaptured_plan_usage`, `plan_fee_unused`, `plan_fee_remainder` | State `not_real_money`. | The amount. |
| Remote compute, external charge | the existing kinds | The charge. | The forecast when made; otherwise state `forecast_not_made`. |

Consequences:

- Over a closed plan month the estimated side adds to its allocated fee. The real side records
  an evidenced payment once on its payment day; it is reconciled to the sum of its linked month
  allocations, not duplicated into each month. A month with only an expected fee has no real
  plan charge. These are separate views and are never added (rule 2).
- A cap counts real dollars, using the high end of a pending real charge (rule 7F). A plan call
  adds no real dollars and does not consume a dollar cap (decision 8).
- A better estimate for an old row is a new linked row. The old row is kept (rules 8H and 12,
  decision 12).

## 11. Where the design frame is corrected

The design frame has items F1 to F11. Each was checked against the rules, the code and the
published plan facts.

| Item | Result | Detail |
|---|---|---|
| F1 one cost function | corrected | The frame makes service tier, context length, region, plan and account optional. Rule 9I makes them required. The contract requires all ten and adds the `NOT_KNOWN` marker (decision 1). |
| F2 dated metered prices | holds, with repairs | Today a price has a date, not an instant. A single price starts at its last check. Checking again moves the start. No lookup returns a floor (dictionary P1-b, P1-c, P2-b, P4-b). The frame says 5 of 76 catalogue models carry dated prices. The packaged files hold 75 models, 1 of them with dated rows. A machine's local layer can add models and dated rows; it was not read. |
| F3 plan lane price | refined | The fee is shared by window time. Weights also depend on tier, context band and date. A token type the provider publishes as not counted is priced at the plan's ordinary rate for its direction with the positive `zero_weight_call_floor` estimate (decision 16), so a published not-counted weight does not make a plan call free. A plan with a zero fee can be declared; it has no plan lane price, and its use is shown only as value at API prices labelled free tier (decision 14). |
| F4 allowance | refined | Window evidence yields the largest capacity proof after display resolution and minimum movement. An API-price comparison is a separate pricing policy, never a capacity proof. Today's code takes a median of tokens without weights (dictionary R3-b, R3-c). |
| F5 rows and month end | corrected | The frame's identity is plan call estimates + true-up + unused = fee. It leaves out the uncaptured usage of F6. Corrected: plan call estimates + true-up + uncaptured + unused = fee. The frame does not say what happens to a window that crosses the end of a month. |
| F6 uncaptured usage | holds | Added: with no reading the two parts cannot be told apart, so one remainder row. Coverage is an upper bound when the allowance is measured. |
| F7 savings | holds | Today the API-price value sits in `est_chat_usd` and is shown as the estimated figure, and `record_saving` refuses the source `plan` (dictionary M1-b, M4). |
| F8 admission | corrected | A held batch expires after its declared interval. An image or search unit gets a finite high end when sourced count and rate evidence exists. Without it, decision 15 applies: an uncapped call is admitted with a warning and its row carries the high-end estimate labelled estimated with the basis recorded as no direct evidence, never a zero or blank amount; a dollar-capped call is refused with a message that states the high-end estimate and names how to set a price. |
| F9 routing | holds, with one line drawn | The sites that compare or rank a plan call at zero today are listed in the build flow (pull request 17). The frame says no path returns zero for a plan token. A path that reports real dollars still shows none for a plan call, because the fee row holds the real dollars (rule 3). |
| F10 where facts live | corrected | The frame keeps readings "in state". A state file keeps the latest value only, so a month cannot be recomputed (dictionary R2, R3-a). Readings become rows. Seven settings that money code reads are not declared (dictionary S1-a). |
| F11 history | holds | Today `delete` drops the original in three flows, and overage is booked as real dollars before any bill (dictionary M1-f, M1-h). |

The published-plan schema represents multiple limits, their window kinds, model scope, published
allowances and weights when those facts are confirmed from a source. No unconfirmed provider-plan
fact is asserted here. A price depending on an unconfirmed fact is labelled estimated.

## 12. New names

Each name below was searched for across `src`, `tests`, `docs`, `specs` and `scripts` with the
structure-aware search and had no match.

- Tables: `call_usage`, `call_usage_quantity`, `usage_unit_definition`, `dated_price`,
  `dated_price_unit_rate`, `price_time_band`, `published_plan`, `published_plan_limit`,
  `plan_limit_model_scope`, `plan_usage_weight`, `plan_period`, `plan_limit_reading`,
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
- Whether any plan has no limit that counts all models. If one does, the fee has to be shared
  between its pools, and this model does not say how.
- Whether a plan call made through a provider's own tool also appears in that tool's mined
  transcripts. `usage_dedup_key` is there for this case; how often it happens is not known.
- Whether one `calls` row can stand for several provider attempts, and whether a batch job is
  recorded per request or per job.
- A structured signal, per provider, that a call ran on paid overage. Today it is a phrase in one
  tool's transcripts (dictionary R5-a).
- Which money columns each rollup table carries (dictionary K2).
- Whether every image token rule has a highest possible count. If one has none, an image whose
  size is not known has no mechanical bound (section 7.1).
- How measured weights (rule 4B, second option) can be worked out from readings. The model stores
  them; the method is not designed here.
