# Money build flow

The order of work that takes the money data from what `data-dictionary.md` describes to
what `target-data-model.md` describes. It is a list of 30 pull requests, numbered 0 to 25
with four inserted A steps.
Each one is small enough to review, and each has a gate: a test of one promise that fails before
the change and passes after. Every gate reports a numerator, denominator, and pass threshold.

- Code is cited as `file:line` against this worktree. Paths are relative to `src/spendguard/` unless
  they start with `tests/`.
- A citation that starts with a colon continues in the file named just before it.
- "B2" and "B3" are two grounding reports made for this plan at the same release (plan lane
  prices; refusals for a missing price). A site marked B2 or B3 was taken from the report and not
  re-read here. The reports are working notes and are not in the repository, so every count taken
  from them is counted again by the gate that uses it.
- "decision N" points to `decisions.md`. "Rule N" is one of the 13 rules restated
  in the target model. "Dictionary X" is a defect in the dictionary.
- Every new test file name below was searched for in the repository and is not in use.

## 1. Derivation

1. **Structure.** The work is a chain of dependencies, not a set of independent tasks. Prices by
   instant come before anything that prices a row. Row shapes come before anything that writes an
   estimate. Plans, readings and plan months come before a plan lane price. A plan lane price
   comes before route comparison and before the month-end close.
2. **What that forces.** The order below. A step that changes behaviour (an admission rule, a
   route comparison) can only land after the step that gives it a real number to use.
3. **Floor.** One pull request per promise that can fail on its own. The rules and the frame hold
   about two dozen such promises, and there are 30 pull requests.
4. **Why this order.** Each pull request names what it needs. Nothing is ordered by preference.
5. **Frame.** An evidenced but inexact price uses its high end for caps; a call with no direct
   price evidence follows decision 15 (owner ruling, 2026-12-23). A plan lane price is positive
   for every plan with a positive fee; a plan with a zero fee has none (decision 14, owner
   ruling, 2026-12-23). Pull requests 8 and 16 install these rules.

## 2. Rules for every pull request

- The gate test is shown failing on the commit before the change and passing on the change.
- Every gate reports passing cases over applicable cases, with a threshold of all. Any coverage
  submeasure also reports its numerator and denominator and its stated threshold. A stored open
  gap is a counted failure of a promised match, never a substitute for a match. Tests inject a
  violation of the promise and prove that the gate fails. Unknown denominators are discovered by
  a complete inventory before the gate is evaluated; a zero denominator cannot claim coverage.
- A new test file lists its cases in its main block. The suite runs test files as scripts.
- No price, fee, limit or threshold is a literal in code. Prices come from the catalogue.
  Thresholds come from declared settings.
- Every new setting is declared in the settings list with a description.
- Every new capability is declared once and appears on the command line, the programming
  interface and the tool-server interface.
- Every new name is checked for uniqueness before a file is created.
- A schema change only adds. It raises the schema version (6 today,
  `store/money_ledger/ledger.py:43`). Old rows are never rewritten.
- No request path makes a model call.
- The pull request says which decisions it depends on.

## 3. The flow at a glance

| # | Title | Needs | Needed directly by |
|---|---|---|---|
| 0 | Layer a local price entry by field (in progress) | | 2 |
| 1 | Add the one cost function and its contract | | 2, 3, 4, and through them all |
| 1A | Retain immutable money evidence and audit authoritative inputs | 1 | 2, 3, 4, 22, 25 |
| 2 | Dated price rows, looked up by instant | 0, 1, 1A | 2A, 5, 6, 8, 11, 12, 21, 24 |
| 2A | Store per-axis, per-unit calculation components | 1A, 2 | 4, 19, 25 |
| 3 | Usage rows say their kind and keep unknown tokens unknown | 1, 1A | 4, 15, 24 |
| 4 | Money rows carry real and estimated dollars | 1, 2A, 3 | 5, 8, 14, 16, 22, 24, 25 |
| 5 | Row writers price by the call's instant | 2, 4 | 7, 25 |
| 6 | Estimators and route inputs ask the cost function | 2 | 7 |
| 7 | Reports and remaining readers ask the cost function; the old arithmetic goes | 5, 6 | |
| 8 | Admit evidenced estimates within caps; handle no evidence explicitly | 2, 4 | 9, 10, 11 |
| 9 | Hold a paid batch whose price is only estimated | 8 | 10, 24 |
| 10 | Apply the same price-evidence rule on remaining surfaces | 8, 9 | |
| 11 | Record one estimated price row for a model the catalogue lacks | 2, 8, 23 | |
| 12 | Declare held plans in settings; publish plan facts in the catalogue | 2 | 13, 14, 15, 24 |
| 13 | Keep every plan limit reading | 12 | 15, 19, 24 |
| 14 | Open a plan month and post evidenced fee charges | 4, 12 | 16, 19, 23, 24 |
| 15 | Estimate each plan's weights and allowance | 3, 12, 13 | 16, 19, 24 |
| 16 | Price a plan call at its plan lane price | 4, 14, 15 | 17, 19, 20, 24, 25 |
| 16A | Record admission-time plan coverage and overage tariff | 16 | 17, 23 |
| 17 | Compare routes at the plan lane price | 16, 16A | 18 |
| 18 | Replace the wording that calls a plan lane free | 17 | |
| 19 | Close a plan month: true-up, uncaptured usage, unused part, identity, coverage | 13 to 16A | 20, 24, 25 |
| 19A | Freeze issued-report manifests and contribution membership | 19 | 20, 25 |
| 20 | Show guarded savings as their own axis | 16A, 19, 19A | |
| 21 | Cross-check list prices and raise an alarm over 10% | 2 | 24 |
| 22 | History corrections keep the original | 4 | 23, 25 |
| 23 | Bill lines and matches; overage stays pending until billed | 14, 22 | 11, 24, 25 |
| 24 | Verify the schema contract for every named money table | 1A, 2, 2A, 3, 4, 9, 12 to 16A, 19, 19A, 21, 23 | 25 |
| 25 | Reconcile usage and money on request | 4, 5, 16A, 19, 19A, 22 to 24 | |

Three groups can run side by side once pull requests 2 and 4 have landed: 5 to 7 (call sites),
8 to 10 (admission), 12 to 20 (plans). Pull request 11 is the exception: it records its
estimated rows after pull request 23, because the bill lines that rank first in its evidence
land there.

## 4. The pull requests

Each entry reads: source, step, gate, output; then what it leaves unchanged.

### 0. Layer a local price entry by field (in progress on its own branch)

- **Source.** The local catalogue layer (`store/reference_data/catalog_price_authoring.py:65-124`,
  `store/reference_data/model_catalog.py:458-484`).
- **Step.** A local price entry that sets some rate fields no longer hides the shipped values of
  the others.
- **Gate.** The test on that branch, which was not read here. It reports retained shipped rate
  fields out of all shipped fields not overridden locally; threshold all. A fixture overriding
  one field and losing a different shipped field fails. Before the change those values are
  hidden (dictionary P2-c).
- **Output.** A local entry no longer changes rates it does not name.
- **Leaves unchanged.** Whether a machine may change a list price at all. That is decision 7
  and is acted on in pull request 21.

### 1. Add the one cost function and its contract

- **Source.** Rules 6 to 9. The catalogue records as they are
  (`store/reference_data/pricing.py:497-558`).
- **Step.** Add `cost_of_usage`, `UsageCost`, `NOT_KNOWN` and the three errors, as section 7 of
  the target model defines them. Metered kinds are priced from today's records. Define the plan
  interface here; pull request 16 makes that branch callable after its plan, period, weight and
  allowance evidence exists. No caller yet.
- **Gate.** `tests/test_cost_of_usage_contract.py`. Leaving out each of the eleven arguments is an
  error that names it (eleven cases), including reasoning level. Each invalid value is rejected. An unknown model with price
  evidence returns an estimate; a high end exists only with exhaustive evidenced rate and count bounds. With no dated price evidence for the model it
  returns a sourced estimate where possible; if a search-call unit has no sourced rate it retains
  `rate_not_known` and uses decision 15's catalogue-wide median proxy for an estimated total,
  or only the priced subtotal and unpriced-unit count when that kind has no catalogue row. An exact price gives
  low, high and amount equal only for provider-reported quantities and sufficiently precise
  occurrence time. A million estimated tokens at an exact $10 per million rate is estimated;
  the provider's later report of 400,000 tokens yields an exact $4 computation. A day-only call
  crossing a noon price change is not computed exact.
  For every catalogue model with a price, the result equals today's `realtime_cost` and
  `batch_cost` for the same tokens. Fails before: the function does not exist.
  Coverage: models compared, out of 72 with a price. Each of the 3 without a shipped price
  returns an estimate when a sourced rate or catalogue-wide proxy exists, or `rate_not_known`
  with no invented total when no catalogue row prices the unit kind.
- **Output.** One function with a tested contract.
- **Leaves unchanged.** Every caller and every stored number.
- **Depends on** decision 1 (the `NOT_KNOWN` marker). The plan kind
  receives its full lane price in pull request 16.

### 1A. Retain immutable money evidence and audit authoritative inputs

- **Source.** Provider responses, price passages, readings, bills, daily totals and all direct
  writers of quantities, prices, weights, settings, matches and attribution.
- **Step.** Add immutable `money_evidence`, retention and deletion records, content references,
  and append-only versions or audited transitions for every authoritative input. Direct writes
  pass the same audit boundary as normal writers. The record says when content is unavailable.
- **Gate.** `tests/test_money_evidence_and_input_audit.py` reports referenced retained evidence
  out of all new authoritative inputs, and audited transitions out of all mutations, both all.
  Changing a quantity from one million to two million after a $2 calculation must leave a
  transition and recalculate to $4 under approval; a direct SQL update with no transition fails.
  Deleting a provider response leaves a deletion record and a named reproduction gap.
- **Output.** Reproducible inputs and visible evidence gaps before price rows are migrated.

### 2. Dated price rows, looked up by instant

- **Source.** The packaged catalogue: 72 models with a single price, 1 of them with dated
  intervals, the fractions used to derive missing rates, and each price's source and check date.
- **Step.** Add `dated_price`, `dated_price_unit_rate`, `price_time_band` and
  `usage_unit_definition` to the catalogue and render today's prices into them. Each unit gets its
  own rate. A derived rate is marked derived. A start is an instant. Each source reread creates
  an append-only source-check observation; the original `source_read_on` never changes.
  `cost_of_usage` reads these rows and propagates the selected row's evidence label.
- **Gate.** `tests/test_dated_price_lookup_by_instant.py`. An instant inside a row's range returns
  that row. An instant before the first row returns the nearest later row labelled historical
  proxy, unless dated evidence proves a lower bound
  (fails before: the lookup raises, `store/reference_data/pricing.py:523-525`). Checking an
  unchanged rate again leaves its start and source date where they were, and appends a check (fails before:
  `store/reference_data/catalog_price_authoring.py:60` together with `:114`). A band is chosen in
  the band's own time zone. A unit with no shipped rate follows the evidence order and gives an
  estimate if a sourced rate or catalogue-wide proxy exists, otherwise `rate_not_known` and no total; it never uses the input rate (fails
  before: `store/reference_data/pricing.py:587-589`).
  Coverage: models with at least one dated row, out of 72; rows with a source address, out of all
  rows.
- **Additional gate.** A January $2 row, February $5 row and $3 alternative leave January
  priced at its own $2. If only February is known, January is an estimated proxy, not an
  asserted “at least $5” or floor. An estimated `metered_list` row remains estimated through
  `UsageCost` and money. Rereading its page creates a source-check record without mutating the
  price row.
- **Output.** Prices by instant, each with a source and a label.
- **Leaves unchanged.** The price of every catalogue model today. The parity cases of pull request
  1 still pass.

### 2A. Store per-axis, per-unit calculation components

- **Source.** Target model sections 5 and 6: quantities, rates, weights, sources and rounding.
- **Step.** Add immutable `money_calculation_component` rows for each real, estimated and
  API-price-value contribution. Stamp quantity and time basis, selected price and weight
  versions, source evidence and rounding version. Close input manifests name component versions.
- **Gate.** `tests/test_money_calculation_components.py` reproduces every new axis from its
  components, with zero nano-dollar residual. A $2 plan component and $20 API-price-value
  component stay on separate axes. If the API rate later makes the latter $30, an approved new
  component version explains $30 while the original $20 remains reproducible. A single price
  pointer or overwritten component fails.
- **Output.** The component contract is ready before money rows adopt it in pull request 4.

### 3. Usage rows say their kind and keep unknown tokens unknown

- **Source.** Every writer of a call or a mined turn: `record_call`
  (`store/call_corpus/calls.py:701`; 19 calling lines in 12 files by search), the writers of plan
  call records (B2 lists 10: the lane writer, re-read here at
  `generate/execution/adapters.py:2135-2140`, and nine others; the lane writer also has a recovery
  path), and the transcript miners.
- **Step.** Add `call_usage` and `call_usage_quantity`. Each writer adds one usage row with one of
  the three kinds and separate units. Unknown stays empty. Each batch request gets its own
  `call_usage` row. `usage_dedup_key` uses a provider request ID where known, else a source-local
  identity. Candidate duplicates enter `possible_duplicate` before commit; identity evidence
  merges them through a linked correction after decision 12 approval. A suspected duplicate
  group contributes only its evidenced minimum to a provisional total and shows its excluded
  amount range. No preferred row is invented when evidence does not establish one. Each writer
  creates the usage row and its first linked money
  row in one transaction. This pull request adds `spend_events.entry_kind` and `usage_id` with
  their foreign key and commit constraints before either side uses them; pull request 4 adds
  the remaining money-axis columns. The commit check rejects a usage row without money. The database itself,
  not only the write function, refuses a one-sided row: a call-kind money row requires a usage
  link and a usage row requires money, so a direct insert outside the write function cannot commit
  either one. Install the `call_usage` and `call_usage_quantity` indexes with the tables.
- **Gate.** `tests/test_usage_row_kind_and_unknown_tokens.py`. A kind outside the three is
  rejected by the table (fails before: `calls.kind` is free text,
  `store/call_corpus/calls.py:440-449`). A plan call with no reported tokens stores empty, not 0
  (fails before: `generate/execution/adapters.py:2135-2140`). Fresh, cached and cache-write input
  land in three units for the lane writer and for the miner (fails before:
  `generate/execution/subscription_exec.py:257-258`). One request reported by two sources with
  the same provider ID gives one row. A source-local transcript candidate remains an open
  `possible_duplicate` gap until evidence resolves it. A receipt or ledger total that includes
  both rows of a possible-duplicate pair fails: the gate reports the count of unresolved groups,
  their provisional minimum and excluded range, and the count of totals that double-counted a
  group, with a threshold of zero double-counted totals. Two genuine $40 requests suspected of
  duplication show a provisional $40 and a $40 to $80 range until adjudication; no individual
  row is declared preferred without evidence. Two requests in one
  batch give two rows. A failed money insert rolls the usage insert
  back (fails before: independent writers
  can leave an orphan). A direct insert of a call-kind money row with an empty usage link is
  refused by the database, and a direct insert of a usage row whose money never commits is refused
  at commit (fails before: no constraint exists, so both one-sided rows commit). A served plan
  call whose usage and money rows did not commit does not return as a silent success: the
  uncommitted write is queued for retry, and a call whose rows still did not commit after the
  retry is a loud recording failure, not served text with no ledger rows (fails before: the lane
  writer swallows the recording error and returns the served text,
  `generate/execution/adapters.py:2132` and `:2142-2143`). A charged $0.02 timeout followed by
  a charged $0.02 retry has two attempts linked to one root and $0.04 effective charge; a
  refusal is an unserved attempt and a timeout without charge evidence is `charge_unknown`.
  Estimated counts and a day-only occurrence spanning a rate change cannot be `computed`.
  A refusal at 10:00 has `occurrence_basis = not_served`, an attempted instant and no served
  instant or priced usage; a timeout with service only bounded from 10:00 to 10:05 retains that
  interval and cannot be exact. Invented service time or exact pricing fails.
  Coverage: writers that add a usage row, out of all writers found by
  walking the source tree; committed usage rows with linked money, out of all committed usage
  rows; batch requests with retained identities, out of all batch requests; served calls whose
  rows commit, out of served calls. Every target is all. A retry exhaustion fails the last
  measure and raises a loud recording failure.
- **Output.** Usage with a kind, honest counts, attempt lineage and disclosed identity gaps.
- **Leaves unchanged.** `calls` and all its columns. `calls.cost` stays real metered dollars, so
  caps per intent do not move (`store/call_corpus/calls.py:985-1008`).
- **Depends on** decision 10.

### 4. Money rows carry real and estimated dollars

- **Source.** `spend_events` (`store/money_ledger/ledger.py:130-262`), the one kind mapping
  (`manage/admission/budget.py:470-513`), and `cost_of_usage`.
- **Step.** Add the remaining columns of section 6.3 of the target model after pull request 3's
  `entry_kind` and `usage_id`. The kind mapping fills them from
  `cost_of_usage` for metered calls. The older money columns are still written, so every reader of
  today keeps working. A known external charge with no forecast uses `forecast_not_made` on the
  estimated side. Each rollup table is checked for whether it needs the new columns. Install
  the new `spend_events` indexes in this migration.
- **Gate.** `tests/test_money_row_real_and_estimated.py`. Every new row has an amount or a named
  state on each side (fails before: one amount per row, `store/money_ledger/ledger.py:315-319`).
  A metered call with an exact price, provider-reported quantity and precise time has the real
  state `computed` and the label exact. One with
  an estimated price has the real state `pending`, an estimate and only evidenced low/high bounds (fails before: no
  money column at all, `manage/admission/budget.py:507-509`). No sum helper adds the estimated or
  API-price columns into a real total (the column lists at `store/money_ledger/ledger.py:289-291`).
  A known remote charge with no prior forecast has real amount and `forecast_not_made`, and an
  empty estimated amount; a zero estimate fails this case.
  A $10 charge written to old and new columns projects as $10, not $20; a legacy $10
  `est_chat_usd` remains a $10 API-price value. A corrected or duplicate row contributes once.
  A $10 exact usage charge on Monday and $10 settlement on Friday contributes $10 incurred
  on Monday and $10 cash paid on Friday, never $20 incurred or Monday cash; an unpaid $10
  invoice contributes $10 incurred and $0 cash paid (decision 18).
  Coverage: writers of money rows that fill the new columns, out of all writers found by walking
  the source tree; rollup tables reviewed, out of the 8 named in the dictionary; call-kind money
  rows with matching usage, out of all call-kind money rows, target all (fails before: no link).
- **Output.** Incurred, cash-paid and estimated axes on every new row, each with its own state.
- **Leaves unchanged.** Old rows. Today's totals. `est_chat_usd` is still written.
- **Depends on** decision 2.

### 5. Row writers price by the call's instant

- **Source.** The writers that price a row after the fact: the two rate stamps
  (`store/call_corpus/calls.py:37-54`, `store/money_ledger/ledger.py:492-508`), the transcript
  miner (`generate/spend_capture/claudecode.py:276-293`), the lane value stamp
  (`store/reference_data/lane_stamp_pricing.py:4-12`), and reprice
  (`manage/admission/budget_unpriced.py:20-30`).
- **Step.** Each asks `cost_of_usage` with the row's own instant and records the price row used.
  A mined turn that cannot be priced exactly is recorded with a labelled estimate when a sourced
  rate or catalogue-wide proxy exists; a unit with no sourced rate retains `rate_not_known` as
  a disclosed gap. With no catalogue-priced row for its kind, it records the priced subtotal and
  unpriced-unit count without inventing a complete total. It is never skipped.
- **Gate.** `tests/test_row_writers_price_at_call_instant.py`. A row dated before a price change
  gets the older price (fails before: today's price is used,
  `store/money_ledger/ledger.py:492-508`, `generate/spend_capture/claudecode.py:278`). A mined
  turn with an unknown model is recorded with an estimate when a sourced rate or catalogue-wide
  proxy exists, or the named unpriced state otherwise. A $0.01 priced token charge plus two
  unpriced search calls stays a $0.01 subtotal with two unpriced units and no total when no
  catalogue row prices search calls (fails before: skipped at
  `generate/spend_capture/claudecode.py:277-283` while the file's progress mark moves on,
  `:296-297`). The price row id is on the row.
  Coverage: row writers moved, out of row writers found.
- **Output.** Past rows priced at the price of their time.
- **Leaves unchanged.** Amounts for rows dated today.

### 6. Estimators and route inputs ask the cost function

- **Source.** The call sites of the old price functions. By search, including the row writers of
  pull request 5: `realtime_cost(` on 77 lines in 39 files, `pricing.price(` on 34 lines in 27
  files, `batch_cost(` on 21 lines in 10 files, `cost_or_unpriced(` on 13 lines in 11 files. Of
  these 145 lines, 8 are definition lines. The rest are calls, or text that names a call.
- **Step.** Estimators (the estimate before a call, batch estimates, forecasts) and the metered
  side of route comparison call `cost_of_usage` at the current instant.
- **Gate.** `tests/test_cost_call_sites_use_cost_of_usage.py`. A syntax-tree inventory fixes
  the estimator and routing call-site set owned by this pull request. The gate reports migrated
  sites out of that complete set, threshold all, and separately reports old arithmetic sites
  remaining for pull request 7. A surviving old call in the owned set fails. Parity covers every
  catalogue model with a priced row. Fails before: the owned sites still call old arithmetic.
- **Output.** One source for every estimate of a metered price.
- **Leaves unchanged.** Every estimate for a known price. Plan lane economics, which change in
  pull request 17.

### 7. Reports and remaining readers ask the cost function; the old arithmetic goes

- **Source.** The call sites left after pull requests 5 and 6.
- **Step.** The last call sites move. `realtime_cost`, `batch_cost`, `cost_or_unpriced`,
  `input_cost_lower_bound` and `price_card_token_cost` keep their names for callers outside the
  package and call `cost_of_usage`. Their own arithmetic is removed. The check of two literal
  rates (`store/reference_data/pricing.py:673-682`) becomes a check against the dated rows.
- **Gate.** The walk of pull request 6 reports old arithmetic call sites outside the wrappers,
  threshold zero, and migrated sites out of all discovered sites, threshold all. A remaining
  old call fails. Fails before: the count is above zero. The parity cases still pass. Every
  report reader and rollup uses the authoritative mixed-history projection; a $10 charge in
  both legacy and new columns must report $10, and a $20 report fails.
- **Output.** One place where a price becomes dollars.
- **Leaves unchanged.** The public names, and their results for known prices.
- **Depends on** decision 1: the old functions take no tier, region or account, so they pass
  `NOT_KNOWN`.

### 8. Admit evidenced estimates within caps; handle no evidence explicitly

- **Source.** B3 items 1, 2 and 5. The realtime handler for a missing price
  (`manage/admission/gate.py:1768-1775`): it refuses when a covering cap exists and admits with a
  warning when none does. The image case (`:1790-1798`, `:1824-1826`): an image on a model with
  no rule for counting its tokens is refused whether or not a cap exists. The surfaces priced per
  unit and realtime embeddings, which use the first handler (B3).
- **Step.** With inexact price evidence, check a dollar cap against a finite evidenced exposure
  bound when one exists. Search decision 15's sourced-rate order first and use a rate found there.
  If a unit has no sourced rate after that search, retain `rate_not_known` as a counted,
  disclosed gap; use the median of the dated catalogue's rates for the same unit kind and
  direction across all providers, name the source rows, and label the total as an estimate,
  `catalogue-wide proxy, low confidence`, never exact or a bound or ceiling. The catalogue
  maximum may appear separately as a non-evidenced estimate-range high end, never as the estimate
  or a cap ceiling. With no catalogue row priced for that kind, retain its units and flag, show
  only the priced subtotal and count
  of unpriced units, and alert for a price to be added. Admit the call with a warning
  even when capped exposure has no proved ceiling; disclose that cap gap. A later rate leads to
  a correction under decision 12.
- **Gate.** `tests/test_unknown_price_admits_with_high_end.py`. An unknown model under a cap is
  admitted with a warning even without an evidenced finite exposure bound. An image on a model with no counting rule is
  admitted when finite evidence gives a high end within the cap (fails before: refused,
  `manage/admission/gate.py:1790-1798`). A high end above the cap is refused and the cap is named.
  An image or search unit with no finite high end is admitted under a dollar cap with a warning
  and unresolved cap exposure, with a named `rate_not_known` state. A same-model dated sourced
  rate of $2 per million gives a $2 estimate for one million units, even when other dated
  same-kind rows are $4 and $9 per million. When none of these rows supplies an applicable
  sourced rate after the search, the $2, $4 and $9 per-million rows yield a $4-per-million
  proxy: one million units gives a $4
  estimated total labelled `catalogue-wide proxy, low confidence`, with all three source rows
  named and the gap counted. The optional $9 estimate-range high end is labelled not evidenced;
  it is neither the estimate nor a ceiling or refusal trigger. With zero
  catalogue-priced rows for that kind, no number is written for that unit and an alert asks for
  a price. A $5 proxy without exhaustive evidence cannot supply `high_usd = $5` or prove a
  cap pass. A $5 proxy with no evidenced ceiling under a $10 cap admits with a warning; an
  evidenced $12 high end under that cap refuses. A fixture with $0.01 of priced tokens and two
  unpriced search calls, when no
  catalogue row prices search calls, reports a $0.01 subtotal and two unpriced units but no
  total. The request path makes no model call. A separate cap
  fixture has $8 pending real exposure and a proposed call with an evidenced $5 high end under
  a $10 cap; it refuses while the
  booked real total stays unchanged.
  Coverage: correct admission outcomes, out of all price-evidence and cap combinations; target all.
  Coverage: B3 items closed, out of the 11 kinds of place B3 lists. This pull request closes
  items 1, 2 and 5.
- **Output.** Rule 7 holds for realtime calls.
- **Leaves unchanged.** Caps and their values. The batch door.

### 9. Hold a paid batch whose price is only estimated

- **Source.** B3 items 3, 4 and 6. The batch door for a missing price and for an image with no
  counting rule (B3: `manage/admission/gate.py:898-956`, `:2445-2451`; the handler at
  `:1778-1783` was read here: it refuses when a cap is finite or a covering cap exists). Four
  submit functions that return an error and no batch (B3: three in
  `generate/execution/submit.py`, one in `generate/execution/embeddings.py`). The batch gate table
  (`manage/admission/bulkgate.py:120-127`).
- **Step.** Add `batch_price_approval`. A paid batch whose cost label is not exact is put in the
  state `waiting` instead of being refused. One capability, declared once, lists holds, approves
  and refuses, on all three interfaces. A background step marks a hold `expired` after the set
  time. An approved estimate-only paid batch may submit with a named unresolved exposure when no
  evidenced ceiling exists; an evidenced high end over a cap still refuses submission.
- **Gate.** `tests/test_batch_price_approval_hold.py`. A batch with an estimated price is neither
  submitted nor refused: it waits (fails before: refused). Approving submits it. A hold approved
  while its high end is above a cap is not submitted: submission checks the high end against the
  caps again and refuses, naming the cap (fails before: approval submits with no cap check). A
  paid batch with an unsourced unit retains `rate_not_known`, uses a catalogue-wide proxy
  estimate when available and waits for explicit approval; a cap with unknown bound remains a
  disclosed gap after approval. A fixture with $0.01 priced tokens and two unpriced search
  calls has only that subtotal, two unpriced units and no evidenced cap bound or total when no
  catalogue row prices search calls. A
  hold past its
  time is `expired` and is not submitted. A batch with an exact price is never held. The three
  interfaces show the same holds.
  Coverage: batch paths that go through the hold, out of those B3 lists: the batch door and the
  four submit functions. B3 items closed: 3, 4 and 6.
- **Output.** Rule 7's wait for a paid batch.
- **Leaves unchanged.** Batches with exact prices. A running job is never cancelled.
- **Depends on** decision 9.

### 10. Apply the same price-evidence rule on remaining surfaces

- **Source.** B3 items 7 to 10 and 13, not re-read here except where a line is cited. Functions
  that only estimate and raise to the caller. Work refused before spend when the caller set a
  budget. Work refused with no budget involved: delegation, model preflight, tier settings, one
  adapter path, one remote compute capture path, and the doctor check. The billed-ceiling scope.
  Three places that take a zero in place of a price: the vision estimate on the tool server, the
  corpus estimate and the bulk delegate's running budget. The function behind the first two
  returns 0.0 (`store/reference_data/pricing.py:612-622`).
- **Step.** Each uses sourced rates and finite bounds when available. A unit with no sourced
  rate retains `rate_not_known` and uses decision 15's catalogue-wide proxy when available;
  with no catalogue-priced row for its kind, work warns, records only the priced subtotal and
  unpriced-unit count, and alerts for a price. Capped work with
  unknown bound discloses exposure; estimate-only paid batches wait for approval. A place that returned zero
  returns this named state instead. Diagnostics report the same state.
- **Gate.** `tests/test_unknown_price_other_surfaces.py`. One case per B3 item and per zero place.
  Each fails before with a refusal, a raised error or a zero. A capped request with $5 proxy
  and no evidenced ceiling admits with a warning and no invented high end; a proved $12 high
  end against a $10 cap refuses.
  The $0.01 priced-token plus two unpriced-search-call fixture, with no catalogue row pricing
  search calls, displays only the $0.01 subtotal and two unpriced units on every surface.
  The $8 pending plus a proposed call with an evidenced $5 high end under a $10 cap refuses
  without booking $8.
  Coverage: B3 items closed, 11 of 11: items 1, 2 and 5 in pull request 8; 3, 4 and 6 in pull
  request 9; 7 to 10 here; item 11, the dated lookup that raises, in pull requests 2 and 5. Zero
  places closed: 3 of 3.
- **Output.** Rule 7 holds on every surface.
- **Leaves unchanged.** A refusal because a cap is truly too small.

### 11. Record one estimated price row for a model the catalogue lacks

- **Source.** The evidence of rule 7E: our bill lines and billed rows, our measured use, the
  provider's page (the refresh capability, `store/reference_data/refresh.py:124-150`), the copy of
  a public price list, the closest model.
- **Step.** A background job, never on a request path. For a model that was priced by the
  provider's highest rate, it gathers the evidence in rank order, our own bill lines and billed
  rows first, and records one `dated_price` row
  with the label estimated and its method. Bill lines are available because this pull request
  follows pull request 23, where they land. When higher-ranked evidence arrives after a row was
  recorded, the estimate is reconsidered: a proposed linked correction includes a dry run and
  waits for owner approval under decision 12. The old version remains effective until then.
  "The closest model" is judged by a model, after an estimate of what that judgement
  costs, and is recorded once. Later calls use the row.
- **Gate.** `tests/test_estimated_price_row_for_unknown_model.py`. The second call for the same
  unknown model uses the recorded row. The judgement runs at most once per model. The request
  path makes no model call. A later shipped row takes over. A row recorded from the public price
  list is reconsidered when a bill line for that model arrives, and the bill-line evidence wins
  in the proposal. The effective history changes only after owner approval; declining the
  proposal keeps the old version and records the unresolved price gap (fails before: no such row is ever
  recorded, and one path returns 0.0 (`store/reference_data/pricing.py:612-622`)).
  Coverage: models seen without a shipped price and with usable rate evidence that have an
  estimated row, out of all such models; target all. Models with no sourced rate retain
  `rate_not_known` and use a catalogue-wide proxy estimate when available; with no catalogue
  row priced for the unit kind, they have only a priced subtotal and unpriced-unit count. They do not
  enter that denominator.
- **Output.** A lasting, labelled price for an unknown model.
- **Leaves unchanged.** Shipped prices.

### 12. Declare held plans in settings; publish plan facts in the catalogue

- **Source.** The published plan facts gathered for this plan, each to be re-read on the
  provider's own page. The settings list (215 declared settings). The 7 settings that money code
  reads without a declaration (dictionary S1-a).
- **Step.** Declare `held_plans` in the settings list. Add `published_plan`,
  `published_plan_limit`, versioned `plan_limit_model_scope` and published initial
  `plan_consumption_weight` rows where providers publish numeric values; qualitative counting
  facts leave numeric weights unresolved. Each fact carries its source, the
  date it was read and an empty confirmation date. Declare the versioned waiting-cost schedule
  zone, defaulting to the configured account zone (decision 20).
  Declare or remove the 7 undeclared settings. Version billing and reporting calendars with
  account zone, renewal rule and half-open UTC period boundaries before plan periods open.
- **Gate.** `tests/test_held_plans_and_published_plan_facts.py`. Every setting that money code
  reads is declared (fails before: 7 are not). A published fact with no source or no read date is
  rejected. A scope is keyed by limit version and model; changing a promotion's scope preserves
  both versions and selects the version at the call instant. A zero-fee held plan declaration is
  accepted (decision 14): no plan lane price, no plan token price and no plan call amount is
  written for it, never zero, and its calls are shown only as value at API prices labelled free
  tier. No shipped file holds a fee the user pays. A usage instant at 00:30 UTC on December 1
  can still be November in Los Angeles but December in UTC; membership follows the selected
  calendar. A January 31 renewal's successor is the defined February boundary, not an invalid
  February 31. A boundary instant belongs to exactly one `[start, end)` UTC interval.
  A declared account zone of UTC makes a 02:30–03:30 UTC wait cost $50 on every
  machine; changing the configured zone changes only later schedule versions. A machine-local
  zone overriding it fails.
  Coverage: lanes whose provider has a published plan with limits, out of 6; published facts
  confirmed on the provider's page, out of all. The second number starts at 0, and every price
  that depends on an unconfirmed fact is labelled estimated.
- **Output.** Plans and limits as data, with sources.
- **Leaves unchanged.** The lane registry, routing and the receipt.

### 13. Keep every plan limit reading

- **Source.** The readers and the snapshot (`platform/lanes.py:641-711`), and the store of 60
  samples (`analyze/treasury/lane_economics.py:44`).
- **Step.** Add `plan_limit_reading`. Each read writes one row per bucket. A bucket is matched to
  a published limit after an evidence-backed agentic mapping; later readings use that stored
  exact label. Changed or ambiguous labels remain unmatched. The snapshot stays for the fast
  path.
- **Gate.** `tests/test_plan_limit_reading_kept.py`. Two reads give two rows (fails before: the
  snapshot is replaced, `platform/lanes.py:708`, and samples stop at 60). A reader with no data
  stores `no_data` and no fraction. A label with no published limit is kept and reported. An
  ambiguous mapping cannot enter the matched count; a reviewed mapping can.
  Coverage: buckets with adjudicated mappings, out of buckets seen, per lane; threshold all for
  a lane claimed complete. Unmatched buckets remain a reported failing gap for that claim.
- **Output.** A history of readings that a month can be recomputed from.
- **Leaves unchanged.** What the headroom function returns. Admission.

### 14. Open a plan month and post evidenced fee charges

- **Source.** `held_plans`. The built-in assumed plans
  (`analyze/spend_reporting/receipt_tally.py:901-914`).
- **Step.** Add `plan_period`. A background step opens each billing month with an expected fee
  labelled estimated. A minimal invoice-line or recorded-payment evidence intake precedes
  posting. An invoice and a recorded payment for the same charge resolve to one stable
  `payment_evidence_id` before insertion; differing source IDs require evidence-backed agentic
  review, and an ambiguous second item remains open without a second real row. Only that charge
  identity posts one incurred `plan_fee_charge` on the charge date, or the payment evidence date
  when no earlier charge evidence exists. A failed card charge without invoice evidence posts
  none. Add immutable `settlement_event` payment/refund rows and
  `charge_settlement_allocation` rows. Each settlement posts cash on its own date and allocates
  to the charge identity without another incurred row. A longer term allocates the one charge in whole nano-dollars:
  equal base shares and the last month takes the remainder. `plan_period.fee_money_row_id` links
  its funded months to the row. Pull request 23 expands the evidence intake into reconciliation.
  Usage and posting instants are separate. A late arrival into a locked month posts a linked
  correction in an open period after decision 12 approval while preserving its original usage
  date.
- **Gate.** `tests/test_plan_fee_row_per_period.py`. One invoice line or recorded payment gives
  exactly one real fee row, also when the step runs twice. An invoice followed by its recorded
  payment retains one row; ambiguous identity remains open and never posts another row (fails
  before: there is no fee row without an invoice import). A declaration without charge evidence
  gives only an expected fee, even after a failed payment. A yearly charge is incurred once and its
  monthly nano-dollar shares sum exactly
  to that charge, with the remainder in the last month; twelve incurred rows fail. A $100
  invoice on Monday paid Friday yields $100 incurred Monday and $100 cash Friday; a $100 invoice
  paid $60 Friday and $40 Monday yields one $100 incurred charge and two cash dates; an unpaid
  invoice still yields $100 incurred and no cash, and a failed card attempt adds no cash. With no plan
  declared, no assumed amount enters the real total (fails before:
  `analyze/spend_reporting/receipt_tally.py:785`, `:822-823`).
  Coverage: evidenced charge identities with exactly one real fee row, out of distinct evidenced
  charge identities (one invoice and its payment is 1/1, never 1/2); real fee
  rows with charge evidence, out of real fee rows; term allocations summing to their charge,
  out of payment terms. Every target is all.
- **Output.** One incurred fee row per charge, separate cash settlement, and a plan month funded for every month of the term.
- **Leaves unchanged.** Full bill-line matching, until pull request 23.
- **Depends on** decisions 3, 11 and 18.

### 15. Estimate each plan's weights and allowance

- **Source.** `plan_limit_reading`, `call_usage`, provider-published counting facts and separate
  consumption and allocation weight versions, scoped by held account, limit and independent pool.
- **Step.** Add `plan_allotment_estimate`, `plan_consumption_weight`,
  `plan_fee_allocation_weight`, `call_usage_limit_consumption` and `plan_weight_accuracy`.
  Initialize consumption weights from
  dated, sourced provider publications. Fit them from many complete intervals of fraction-used
  readings and token counts by model and kind over the same span; record reasoning level on every
  row and give it a separate consumption coefficient only when it reduces prediction error
  beyond token counts. Report predicted versus shown fraction per plan/week and gate accuracy
  against a declared setting. With no reading, retain only estimates supported by dated provider
  publications; if those publications give no numeric basis, mark the numeric weight unresolved.
  Allowance follows section 8.2 of the target model using consumption weights only. Allocation
  weights and their own scale spread the fee; API prices never change capacity. Choose the
  capacity limit and record independent pools and comparable capacity evidence.
  Retire the median estimate (`analyze/treasury/lane_economics.py:135-143`) and the reading of a
  window's length from words in its label (`:50-51`, `:172-182`).
- **Gate.** `tests/test_plan_allotment_estimate.py`. Fixture windows with distinct consumption
  fractions yield their implied capacity, not their median. A window that moved less than the
  minimum is not used alone. A confirmed published allowance wins. With no reading the method is
  `closest_plan` or `configured_initial` only with a provider-published numeric basis and its source;
  otherwise the numeric consumption allowance remains unresolved and counts as a disclosed gap.
  A versioned configured positive provisional allocation scale and weight price every positive-fee plan lane even without provider numeric evidence, with a disclosed evidence-gap warning. A missing configuration reports `rate_not_known`, counts as a pricing-coverage failure and never blocks the call. The consumption estimate is never below the units
  seen in one window. A reading at 10% followed by 90 units after that reading cannot yield
  909 units of allotment; the unobserved tail is unresolved. Report display-rounding bounds
  for each measured interval. A $100 fee and ten measured consumption units establish ten
  capacity units even when the API price is $1; when the separate aligned allocation scale is
  also ten units, the lane price is $10 per allocation unit. Consumption-allotment alternatives
  50, 100 and 200 capacity units change headroom only; separately evidenced allocation-scale
  alternatives 50, 100 and 200 allocation units with a $100 fee yield $2, $1 and $0.50.
  Using capacity alternatives as price denominators fails; without a supported bound report `no_bound`.
  Two aligned intervals with respectively 10 input and 10 output tokens causing 10% and 30%
  movement must predict those distinct movements with fitted model/kind weights; applying one
  weight to both fails. Ten not-counted cached tokens with no observed movement may fit a
  near-zero consumption weight, while their allocation weight remains positive. A third
  10-token interval whose displayed use is 20% but predicted use is 10% fails a fixture's
  declared five-percentage-point weekly accuracy gate and cannot be called measured. Ten units
  counted against a weekly limit but excluded from a five-hour limit yield 10 and 0 in separate
  `call_usage_limit_consumption` rows; one shared coefficient fails. An interval crossing a reset or containing
  unknown usage cannot be fitted. No-reader weights remain labelled estimates.
  Fails before: the function does not exist and the existing estimate takes the median.
  Coverage: positive-fee held plans with a positive estimated allocation price, out
  of all positive-fee held plans; threshold all. Unresolved consumption allowances and missing allocation
  prices are reported separately as gaps. Zero-fee plans report `not_applicable`, never a
  synthetic denominator. The report splits published, measured, closest-plan and configured
  initial methods rather than counting only the first two.
- **Output.** A versioned allowance per limit, with its method.
- **Leaves unchanged.** Every price on a row. Nothing uses the estimate yet.
- **Depends on** decisions 5, 16 and 19.

### 16. Price a plan call at its plan lane price

- **Source.** `plan_period`, `plan_allotment_estimate`, weights, the writers of plan call records
  (10 in B2, see pull request 3) and the miners.
- **Step.** `cost_of_usage` prices a plan call by section 8.1 of the target model. Each plan call
  row gets its estimate, its price row and its API-price value. Its real state is
  `covered_by_plan_fee`. A declared zero-fee plan has no plan lane price (decision 14): its call
  rows record their tokens and the value at API prices labelled free tier, and no plan token
  price and no plan call amount is written, never zero. Each positive-fee plan call retains
  dated consumption and allocation weight versions and its reasoning level. The positive
  allocation weight prices only covered quantity, keyed by held account and independent pool;
  per-limit consumption weights estimate capacity only. A published
  not-counted kind can fit near-zero consumption without becoming a free allocation. Changing
  either version re-prices earlier rows only under decision 12; month-end true-up absorbs the
  difference meanwhile.
- **Gate.** `tests/test_plan_lane_price_never_zero.py`. Every positive-fee plan call with sourced numeric allocation weight and scale gets
  a positive estimate, including a call consisting only of published not-counted units (fails before: a cost of 0.0
  and no estimate, `generate/execution/adapters.py:2135-2140`). Fixture calls independently exercise fresh input,
  cached input, cache write and output rates. The off-peak band is applied in the band's
  zone. A fixture with ten provider-not-counted cached tokens, consumption weight 0.01 and
  allocation weight 1 yields 0.1 consumption units but ten allocation units; swapping the two
  weights or omitting either version fails. A row with a published not-counted type lacking the
  source note, reasoning level or either applied weight fails the gate. A declared zero-fee plan
  writes no plan lane price, no plan token price and no plan call amount; its call rows carry the
  tokens and the API-price value labelled free tier, never a zero amount. A plan with a sourced
  provisional consumption allowance and separate allocation scale has a positive estimated
  price. Its estimated amount never enters real totals. If provider evidence provides no numeric
  allocation basis, a configured positive provisional scale and weight give the lane an estimated
  price with a warning and disclosed evidence gap; a zero price or exact label fails. A 100-unit
  call with 60 covered, 40 overage and $1 per allocation unit records $60 plan allocation,
  not $100; overage is priced separately.
  Coverage: plan call writers that record an estimate, out of 10.
- **Output.** Rule 4 holds on every plan call.
- **Leaves unchanged.** Real totals, caps and `calls.cost`.
- **Depends on** decisions 8, 14 and 16.

### 16A. Record admission-time plan coverage and overage tariff

- **Source.** Provider limit signals, per-unit usage, overage terms and the plan call writer.
- **Step.** Preserve admission-time coverage state and tariff version. Split each unit quantity
  into covered, billable and unresolved parts that sum to the reported quantity. The unresolved
  split remains named until provider evidence or a bill settles it. Add conserved prepaid
  credit lots and movements: purchase is cash paid and an asset; use is incurred at allocated
  paid basis, with face-priced provider usage separately shown;
  refund reverses cash paid; expiry is a separately named incurred loss. Link plan calls to
  beneficiary and independent pool keys for measured fee allocation (decisions 17 and 19).
- **Gate.** `tests/test_plan_coverage_split.py` reports conserved quantities out of all
  reported plan quantities, target all. A hundred units with 60 covered and 40 billed at $0.10
  yield $60 plan allocation at $1 per covered unit and $4 pending overage, not $100 plan
  allocation or a second 100-unit charge. An unknown coverage signal remains
  unresolved. An admission route with $0.20 plan allocation plus $8 overage exposure ranks
  behind an otherwise eligible $2 alternative. A free-tier route has no plan lane price and
  uses only evidenced billable exposure and separately labelled API-price value.
  Buy $100 credit, use $60, refund $20 and expire $20: cash paid is $80 net, incurred cost is
  $60 usage plus $20 expiry loss, and the credit balance is zero; recording $160 cash or $100
  usage fails. A $100 pool with $60 evidenced used share assigns only that $60 to measured
  beneficiaries and leaves $40 unassigned unused; assigning $100 to them fails.
  Buying $100 face for $80 and consuming all incurs $80; the $20 face discount is recorded
  once, and $100 incurred fails. Using half that lot first incurs $40 and leaves $40 paid basis;
  $50 incurred fails without a provider conversion rule requiring it. $100 of credits included in a $100 subscription records $100
  incurred fee total, not $200 after use.
- **Output.** Prospective routing can compare overage exposure before bill settlement in PR23.

### 17. Compare routes at the plan lane price

- **Source.** The places that compare or rank a plan call as costing nothing, or at one blended
  figure. Read here: `manage/routing/route_economics.py:52-66`, `:122-130`, `:193-208`;
  `manage/routing/route_horizon.py:137`; `manage/routing/best_value.py:175-191`. From B2:
  `manage/routing/route_utility.py:59-94` (every lane scores above every metered target),
  `manage/admission/plan_admission.py:96-112` (substitutes ranked by that score),
  `analyze/learning/advise.py:150-153` (a rate of 0.0 for a lane with no figure),
  `analyze/treasury/lane_quota_cost.py:198-204` and `analyze/treasury/lane_economics.py:222-225`
  (the blended figure: the fee, times days over 30, over a cap).
- **Step.** Every comparison asks `cost_of_usage` for both kinds. The rule "free while unused
  allowance remains" is removed, and no comparison reads the blended figure. Checks on how much
  of a plan is left stay: they are about capacity, not price.
  Preserve the complete immutable candidate snapshot: eligibility, measured quality, quantities,
  timing, predicted completion, deadline, quota, component costs, price and separate
  consumption-allotment and allocation-price versions, selected baseline and resulting attempts.
  Capability, quality, quota and predicted deadline completion determine eligibility. Compare
  eligible candidates only, choosing the lowest forecast incremental real cash plus fee-allocation
  opportunity cost plus waiting value; waiting value never enters incurred dollars. Use the
  simple positive allocation price as the first estimate, then remaining capacity, reset and
  expected demand to choose the least forecast cost among eligible measured-good routes.
  Disclose uncertain inputs and tie a saving claim to its eligible baseline and actual attempts.
  Waiting cost uses the versioned account schedule
  zone from PR12 by default and splits waits crossing local band boundaries (decision 20).
- **Gate.** `tests/test_route_compare_at_lane_price.py`. No positive-fee plan route reports a
  cost of zero for a call with counted tokens (fails before: 0.0 at
  `manage/routing/route_economics.py:193-208`). A plan with unused allowance is not ranked as
  free. Each existing test that pins an old number (B2 lists them) is judged against the rules,
  then changed, or kept with a reason.
  A $100 fee over 100 units gives $1 per unit: with 90 unused near expiry and no expected later
  demand, the covered plan route beats a $0.50 API route on incremental cost; with one covered
  unit left and later $10 demand, the $0.50 API route wins because using that unit now would
  displace the later use. Ranking solely by the $1 allocation price fails both cases.
  Consumption-allotment alternatives 50 and 200 units
  affect headroom only; separately evidenced allocation scales of 50 and 200 units at a $100
  fee show $2 and $0.50 versus a $0.75 API route. Missing bounds show `no_bound`.
  A selected $1 route versus an independently eligible $10 baseline can claim $9 even if an
  unrelated $5 option was ineligible; a $12 retry makes actual cost $13 and settled saving −$3.
  Omitting that retry from actual attempts invalidates the saving. The candidate and attempt
  snapshot must reproduce the comparison. A zero-fee plan is routed as `free_tier` with no
  plan price; its API-price value is only a separate display figure.
  In the configured account zone, a wait from 01:30 to 02:30 costs $75: half an hour at
  $100/hour and half an hour at $50/hour. A machine-local zone giving $100 fails; a wait
  crossing 06:00 is split the same way. With a noon deadline, a $1 route predicted to finish
  at 12:01 is ineligible and an otherwise eligible $2 route finishing at 11:59 wins. A $75
  wait ranks with forecast costs but adds $0 to incurred dollars.
  Coverage: comparison sites that ask the cost function, out of the 10 listed above.
- **Output.** Routes compared on the same footing.
- **Leaves unchanged.** Lane readiness, and limits and holds on plan use. Checks that are about
  real dollars, where a plan call rightly adds nothing (B2: the switch that refuses metered calls
  at `manage/admission/gate.py:1185`, the escalation ladder's test for billable dollars, the
  billed sums at `manage/admission/budget.py:1013-1026`).

### 18. Replace the wording that calls a plan lane free

- **Source.** 570 lines in 106 files under the source tree hold a zero-dollar whole amount (B2: 287 in
  docstrings, 174 in comments, 109 in string literals). Some of them call a plan lane free. Two
  that were read here: a setting description (`store/configuration/config_schema.py:185`) and
  module text (`analyze/treasury/lane_economics.py:5-6`). Others use the amount for something
  else. Which is which depends on what the line means.
- **Step.** A gated model reviews complete changed text and its context, including lines with
  no dollar glyph, and records whether any statement calls plan usage free. The review is
  estimated before the paid batch and stores verdicts by content hash. Each offending statement
  is reworded to say "plan lane, at its estimated price" for positive-fee plans. An accurate
  `free tier` label for a declared zero-fee plan is permitted. The documents get the same pass.
- **Gate.** `tests/test_no_zero_dollar_lane_wording.py`. Every changed text unit in source and
  money documents has a stored verdict, and zero units have the verdict "calls plan usage free".
  A new or changed unit without a verdict fails. The fixture sentence "Plan calls are free while
  quota remains" fails even though it contains no amount. Fails before: no verdict is stored.
  Coverage: reviewed changed text units, out of all changed text units, target all; units with
  a free-plan verdict, target zero. The 570 historic amount lines are included, not the search
  boundary. A sentence about a positive-fee plan being free fails; an accurate `free tier`
  label for a declared zero-fee plan passes.
- **Output.** Words that match the numbers, and a guard on new text.
- **Leaves unchanged.** Behaviour.

### 19. Close a plan month

- **Source.** Plan calls, readings, the closing allowance and `plan_period`.
- **Step.** Add `plan_period_close` and one capability that closes a plan month, as section 8.3 of
  the target model defines it. It waits for the last window to end, prices the plan month's calls
  at each pool's closing allocation scale, writes true-up, uncaptured and unused rows when evidence resolves
  them, or a `plan_fee_remainder` when it does not. A trailing rolling reading cannot establish
  usage in a shorter final stretch; the close records `rolling_unresolved`. It checks the
  arithmetic identity to the nano-dollar, locks the month and reports capture coverage. The
  true-up uses net effective pre-close estimates at a recorded correction frontier and can be
  signed. Freeze a component-level input manifest and calendar version. Late arrivals to a
  locked month propose a linked correction for decision 12 approval without rewriting the
  issued close.
  Independent pool fee shares follow comparable evidenced consumption capacity. The provider's
  evidenced used fraction fixes each pool's used fee; measured beneficiary allocation units
  divide only that used fee. A difference between captured allocation and evidenced use is a
  reported reconciliation failure, never extra use. The unused share stays unassigned, and
  unknown pool capacity or capture remains unresolved. An approved post-close correction keeps
  the same fee identity and balances a linked signed adjustment against the existing used,
  unused and remainder components. Weekly consumption
  prediction accuracy must pass its declared gate before a measured close claim.
- **Gate.** `tests/test_plan_period_close_identity.py`. Parameterized fixture months close with
  true-up, uncaptured and unused rows and a zero residual (fails before: nothing closes a plan
  month). The final component takes the nano-dollar rounding remainder. A close before fee
  evidence reports `fee_evidence_state = expected`; later invoice or payment evidence adds a
  proposed linked correction and reports `evidenced` only after owner approval. A crossing rolling
  window with only a trailing reading produces
  `rolling_unresolved`, no claimed per-stretch used or unused amount, and a remainder row even
  when its arithmetic residual is zero. A window with no reading gives `no_reading` and one
  remainder row. Closing twice
  changes nothing. Over many generated plan months the parts always add up to the fee;
  uncaptured and unused are nonnegative, while true-up may be signed. An original $30 estimate
  with a +$20 correction before close is $50: with captured $50 and unused $50, true-up is $0.
  An original $80 with −$20 before close is $60: with captured $60, true-up is $0. Corrections
  after close create a linked adjustment and preserve the original frontier. A reading at 10%
  followed by 90 units in an unobserved tail cannot support a 909-unit allotment.
  The December 1 00:30 UTC and January 31 renewal fixtures from PR12 keep the same calendar
  membership; a late locked-month arrival has original usage date and later posting date.
  A $100 fee with two evidenced independent pools of 60 and 40 capacity units gives $60 and
  $40 pool shares. If the first pool used $30 and two beneficiaries measured 2:1 allocation
  units, they receive $20 and $10; its other $30 stays unassigned unused. If the second pool
  used $20, its other $20 stays unassigned. Assigning the $50 unused to a beneficiary or
  splitting the fee twice fails. A week predicting 40% when the provider shows 60% fails a
  fixture's declared five-percentage-point accuracy gate; a `no_reader` week remains estimated.
  Separate close allocation scales of 60 and 20 units on the $60 and $40 pool shares give
  $1 and $2 per unit; one covered allocation unit in each pool closes at $3 total. A single
  denominator fails.
  With a $100 fee and provider-evidenced 20% use, $60 of captured allocation estimates cannot
  raise used fee above $20: the close reports evidenced $20 used, $80 unused and a $40 capture
  mismatch, while captured $60 plus an unresolved $40 remainder balances the $100 fee. A
  resolved $80 unused row before correcting the mismatch fails.
  A later approved +$10 estimate correction to a closed $100 fee previously split $40 captured
  and $60 unused, with no new provider-use evidence, needs a linked −$10 true-up adjustment:
  effective captured use stays $40 and unused stays $60. Merely adding $10 produces $110 and fails.
  Every close reproduces its real, estimated and API axes from its immutable component manifest.
  Coverage: calls captured, out of independently evidenced calls per plan, reported at each
  close when a denominator exists; coverage values or an explicit unresolved state, out of all
  closes, threshold all; closes with the correct fee evidence state, out of all closes, threshold
  all. Closed plan months with residual zero, out of closed plan months,
  threshold all; unresolved rolling windows labelled `rolling_unresolved`, out of unresolved
  rolling windows, threshold all.
- **Output.** Rule 4C holds, and capture coverage is a reported number.
- **Leaves unchanged.** The calendar-month close of provider totals
  (`analyze/spend_reporting/close.py:24-72`).
- **Depends on** decisions 3 and 4.

### 19A. Freeze issued-report manifests and contribution membership

- **Source.** The authoritative mixed-history projection, close manifests and reporting
  calendar. Rebuildable rollups remain caches.
- **Step.** Persist scope, accounting basis, zone and calendar version, ledger cutoff,
  calculation and rounding versions, and exact signed contribution membership when a report is
  issued. Convert the net integer nano-dollar total to server micro-dollars once.
- **Gate.** `tests/test_money_issued_report_manifest.py` reproduces every issued axis and
  contributor from its manifest with zero nano-dollar residual. Monday's project A report of
  $100 remains $100 after Tuesday's −$20 correction and $30 reassignment, while Tuesday's
  current A is $50. Rounding each source row before the total or using a current rollup for
  Monday fails.
- **Output.** Issued reports remain reproducible after corrections and attribution moves.

### 20. Show guarded savings as their own axis

- **Source.** `api_price_value_usd`, `savings`, `decisions`, the receipt and `INTENT.md`.
- **Step.** The receipt and the reports keep the axes separate and never add one into another:
  real dollars as cost incurred in their named components, separately dated cash paid, estimated
  dollars, and guarded savings, measured plus
  counterfactual, as their own third axis. The API-price value of plan usage is a different
  figure with its own label; it is never shown as guarded savings and never summed with it.
  Avoided overage is recorded with its own
  `saving_kind` and is never added to guarded savings or API-price value.
  Savings name the decision, actual attempts, selected eligible baseline, gross or net basis,
  forecast or settled state, and correction lineage. Settlement proposes a revised figure;
  decision 12 approval makes a historical correction effective.
  The lane value cache, which prices 40 days at today's price, is retired. The
  money documents use the same labels.
- **Gate.** `tests/test_guarded_savings_axis_kept_separate.py`. A parameterized fixture shows
  distinct real, estimated and guarded-savings figures, and no total adds any two. A fixture
  whose plan usage carries a configured API-price fixture value greater than its configured fee
  shows guarded savings as the measured-plus-counterfactual figure; the API-price value appears
  only under its own API-price-value label (fails before: there is
  one estimated figure, and it holds the API-price value,
  `store/money_ledger/ledger.py:1347-1352`). Avoided overage is read from its kind, not from the
  first words of a reason text (fails before: `analyze/measurement/guard.py:438-450`). Adding an
  avoided-overage row changes only the separately labelled avoided-overage figure; guarded
  savings and API-price value remain identical. Coverage: report axes with no cross-axis
  addition, out of all report axes, target all.
  A $100 credit purchase followed by $60 use and a $20 refund shows $60 incurred usage and
  $80 net cash paid on their respective dates; a receipt that calls $160 real dollars fails.
  A receipt with $40 of plan-call use and $60 unused shows $40 on its usage figure while the
  close identity is $100; the API-price value is separate. A $10 gross API alternative with
  $8 overage avoided and $2 destination cost yields $8 net API-counterfactual saving and $6
  net avoided overage; these distinct figures cannot be added. If a later bill proves the
  original route was covered, settled net avoided overage is $0 − $2 = −$2: reverse the $6
  forecast and replace it with −$2, a net −$8 adjustment. The $8 API-counterfactual saving
  remains a separate figure.
  A $10 charge present in legacy and new columns appears once in every
  report and server push.
- **Output.** Rule 13 holds, and guarded savings keep their own axis.
- **Leaves unchanged.** Old rows. `est_chat_usd` on an old row is read as the API-price value.
- **Depends on** decision 6.

### 21. Cross-check list prices and raise an alarm over 10%

- **Source.** The two checks that exist (`store/reference_data/sync.py:155-164`,
  `generate/execution/price_identity_judge.py:97-162`).
- **Step.** Add `price_source_gap`. Each check compares rate by rate as a fraction, records every
  difference, raises the alarm above the set fraction, and keeps the difference open until it is
  explained. The copy of a public price list (dictionary P3) stops filling in rates for a model
  that has a shipped row. For any other model it is evidence for an estimate, not a price. The
  local price command and the override variable stop changing list prices.
- **Gate.** `tests/test_price_source_gap_alarm.py`. An 11% difference is stored and raises the
  alarm. A 9% difference is stored without one. Fails before: the test is an absolute 0.01
  (`store/reference_data/sync.py:164`) and nothing is stored. Two machines with different local
  copies give the same price for a catalogue model.
  Coverage: catalogue prices checked against the provider's own page, out of 72; a check whose
  sources do not include the provider's own page does not count toward the number, because the
  provider's page is authoritative for list prices. A second reported number is the prices also
  checked against at least one independent cross-check source, out of 72.
- **Output.** Rules 1, 10 and 11 hold.
- **Leaves unchanged.** The shipped prices themselves.
- **Depends on** decision 7.

### 22. History corrections keep the original

- **Source.** `delete` on money rows (`store/money_ledger/ledger.py:1777-1794`) and its users: the
  overage step (`generate/spend_capture/claudecode.py:690`), the invoice import (`:903`), and
  true-down by its own description (`analyze/reconciliation/ledger_sync.py:229-230`). Also
  `update` in place (`store/money_ledger/ledger.py:902-944`).
- **Step.** These flows reverse or adjust with a linked row instead of deleting or overwriting. A
  change to any historical money amount, including an estimate in an open period, needs a dry
  run of the original and proposed effective totals and an explicit owner yes. A better
  estimate for an open row is a linked row after that approval. The audit records old and new
  quantity, source, price and money components for direct database writes too.
- **Gate.** `tests/test_history_correction_keeps_original.py`. After each of the three flows the
  original rows are still there and the audit chain verifies (fails before: the rows are gone and
  the audit line has no old value, `store/money_ledger/ledger.py:1789-1791`). A change to a locked
  or open historical period without a dry run and a yes is refused. A direct update changing a
  call from one million to two million units and its amount from $2 to $4 fails when it lacks
  the complete old and new component audit. An automatically triggered $20 correction to a
  prior estimate remains proposed until the owner approves it; the original remains effective.
  Coverage: callers of `delete` on money rows that were moved, out of callers found by walking the
  source tree.
- **Output.** Rule 12 holds.
- **Leaves unchanged.** `reverse`, `adjust`, the locks and the audit chain.
- **Depends on** decision 12.

### 23. Bill lines and matches; overage stays pending until billed

- **Source.** The invoice import (`generate/spend_capture/claudecode.py:857-912`), provider totals
  by day (`analyze/reconciliation/truth.py:19-34`) and the overage step
  (`generate/spend_capture/claudecode.py:645-700`).
- **Step.** Add `bill_line` and `bill_match`. An import keeps every line. A fee line is matched to
  the plan's evidenced fee row through its stable evidence identity. Where that identity is
  absent, an agentic decision uses the complete plan, invoice and payment evidence; amount and
  dates are evidence, never an automatic identity decision.
  Usage in an overage window is recorded with the real state `pending` and an estimate, until a
  bill line proves it. Bill identity is scoped to provider account and billing document; a
  repeat import is idempotent and a changed line is a linked revision. A difference between
  bills and rows stays open with its amount and fails reconciliation. Every match is recomputed
  from effective signed bill and money components in their native currency. Conversion and
  payment-date exchange differences have separate rows. The two sides conserve independently;
  an unmatched amount is never made to look matched by netting another bill line.
  Credit purchase and refund settlement events reconcile to their credit lot movements, with
  no fictitious incurred charge allocation. Use and expiry match their own evidence and lot
  movements; a use settles a credit asset but does not create a second cash-paid bill line. An invoice charge
  remains incurred before its later payment, with separate dates (decisions 17 and 18).
- **Gate.** `tests/test_bill_line_match.py`. An import keeps its lines. A fee line turns the fee
  row's state to `billed`. An overage window without a bill has no real amount (fails before:
  booked as real dollars, `generate/spend_capture/claudecode.py:645-700`). A difference is stored
  as open and fails the match gate. A match recorded with a wrong amount fails with its recomputed
  difference, even when an old match row says complete. Reimporting a $50 bill line leaves $50,
  not $100; an amended line reverses the former version and retains both versions. Two $10 bill
  lines cannot both match one $10 money row as $20 of matched coverage; the second $10 remains
  unmatched. A $10 invoice charge remains one bill line and one incurred chain; two immutable
  settlement events allocate $6 and then $4 of cash to it on their own dates. After the first
  settlement, $4 remains unpaid; treating the two payments as bill lines fails. A signed −$3 bill credit and a
  reversed $3 charge conserve their own signed bill and money chains; neither silently covers
  another unmatched line. A €100 bill at a 1.10 booking rate yields $110 booked, while a 1.12 payment rate
  yields $112 paid and a separate $2 exchange difference. Three 0.4 nano-dollar components
  aggregate to one nano-dollar after rounding once; per-line rounding that loses it fails.
  A $100 credit purchase, $60 use, $20 refund and $20 expiry matches $80 net cash and $80
  incurred ($60 usage plus $20 named expiry loss); matching the $60 use as a second cash bill,
  or treating the $20 refund as negative usage, or inventing an incurred charge to allocate the
  purchase settlement, fails. A $100 invoice charged Monday and paid
  Friday stays $100 incurred Monday and $100 cash paid Friday after both imports.
  A $100 invoice settled $60 on Friday and $40 the following Monday has one $100 incurred
  charge and two cash dates; two incurred charges or one collapsed cash date fails.
  Coverage: billed nano-dollars correctly matched to rows, out of all billed nano-dollars, per
  provider and month; threshold all. An open gap counts as unmatched. A fixture with an
  unmatched part of a bill fails below the threshold.
- **Output.** Rules 5D and 11K hold.
- **Leaves unchanged.** The calendar-month statement.

### 24. Verify the schema contract for every named money table

- **Source.** The index and supporting-table matrices in the target model and the schema migrations in pull requests 1A,
  2, 2A, 3, 4, 9, 12 to 16A, 19, 19A, 21 and 23.
- **Step.** Each table-creating pull request installs its listed indexes with the table. This
  pull request audits every named table, column, constraint, state, key and existing and new
  index, checks column order and uniqueness, and runs the named query or check under
  `EXPLAIN QUERY PLAN`. Missing keys and indexes are added in the owning migration. Section 6's
  matrices supply the key, ordered indexes and reference cardinality for the dictionary's batch,
  prediction, decision, rollup, state and change tables. The test enumerates the schema and all
  table, column, constraint and state names tested by this flow against the model; a newly named
  table without a matrix entry fails.
- **Gate.** `tests/test_money_plan_index_contract.py`. Drop any listed index from the prior
  schema and the contract fails; a reversed column order or a nonunique replacement also fails.
  Price lookup by instant, plan-month close, receipt, and both directions of the orphan checks
  use the intended indexes. Coverage: indexed designed tables, out of all designed tables;
  indexed rollup caches, out of all rollup caches found; named tables with their stated key and
  reference cardinality, out of all named tables; listed indexes present with matching columns
  and uniqueness, out of all listed indexes; defined columns, constraints and states exercised
  by the pull requests, out of all such names in the build flow; model contract names exercised
  by at least one gate, out of all model names. Each target is all. A missing
  `receipt_basis_totals` key or access path, an undefined tested state, or an untested model
  constraint fails.
  A fixture omitting the settlement-event date from a $100 credit purchase payment, omitting a separate
  allocation-weight version from a ten-token plan call, or omitting the zone from a 01:30–02:30
  wait scheduled across the 02:00 band boundary fails the schema contract. A $100 fee split
  across independently evidenced 60:40 capacity pools requires two pool shares that sum to
  $100 and a separate beneficiary-use relation; a single generic weight column cannot satisfy
  both weight references. Two pools with different allocation scales require distinct
  `dated_price` limit/pool keys and price rows; a single unscoped row fails. A $100 invoice
  settled by $60 and $40 events requires two settlement identities and one charge identity;
  omitting either new table fails.
- **Output.** Every named money-plan table and tested model contract has a verified schema and gate.

### 25. Reconcile usage and money on request

- **Source.** The usage and money invariant and six checks in the target model's “Tick and tie”
  section, including linked corrections and bill matches.
- **Step.** A reconciliation request checks both orphan directions and compares independently
  computed incurred, cash-paid, estimated and API-price-value vectors per call, day, plan month
  and provider. It checks credit-lot conservation, pool and beneficiary fee conservation,
  weekly consumption prediction against readings, and waiting-cost schedule versions.
  The report includes the checked scope, counts, sums, differences and row identifiers. An
  unexplained difference fails the request; it is never dismissed as rounding. It uses the
  authoritative row-version projection, the issued-report frontier when applicable, and both
  signed sides of bill matching.
- **Gate.** `tests/test_usage_money_tick_and_tie.py`. Inject one orphan in each direction and one
  amount difference at each aggregate level into a copied fixture database; each produces a
  failure identifying the offending rows and scope. An injected `bill_match` row with a wrong
  `matched_usd` amount produces a failure that names the match and the correct amount. A
  corrected row chain and an estimated
  overage pass without moving estimate into real dollars. Every imported bill period is checked
  even without a manual reconciliation request. An unresolved `possible_duplicate` identity
  fails reconciled coverage. A legacy and new $10 amount on one version contributes $10, not
  $20. Two distinct $10 bill lines matched to one $10 row leave $10 unmatched. Suspected
  duplicate $40 attempts remain a $40 provisional amount plus $40 held out, with the $40 to $80
  unresolved range displayed until evidence resolves identity. A 100-unit call with 60 covered
  and 40 at $0.10 overage shows $4 pending and conserves all 100 units. A direct unaudited change
  from one million units and $2 to two million units and $4 fails. A $2 plan component and $20
  API-price component reproduce their separate axes; a later $30 API component leaves the old
  $20 version reproducible. An issued Monday report of $100 remains $100 after a Tuesday −$20
  correction and $30 move; the current report shows the corrected allocation. A call at 00:30
  UTC on December 1 enters November in the configured Los Angeles reporting calendar, while a
  January 31 local posting that falls in February UTC enters January's billing period. A route
  settlement can claim $9 from a $10 eligible baseline against a $1 eligible destination even
  when an unrelated $5 candidate was ineligible; suppressing that claim solely because of the
  third candidate fails. A $12 retry makes actual cost $13 and settled saving −$3; omitting it
  from the retained snapshot blocks a settled claim until the attempt set is complete.
  A credit lot purchased for $100, used for $60, refunded for $20 and expired for $20 has
  zero remaining face, $80 net cash and $80 incurred split into usage and expiry; duplicate
  cash at use fails. A $100 shared fee split into 60:40 capacity pools with $50 total unused
  keeps that $50 unassigned; allocating it to beneficiaries fails. A week with 40% predicted
  and 60% displayed use fails a fixture's declared five-percentage-point accuracy gate, and a 01:30–02:30 wait in the configured zone costs
  $75, not $100. A $10 Monday incurred charge paid Friday has no Monday cash and no second
  Friday incurred charge. Fails before: no reconciliation
  request or bidirectional link check exists. Coverage: usage rows checked for linked money,
  out of usage rows in scope; call-kind money rows checked for usage, out of call-kind money rows
  in scope; call/day/plan-month/provider groups compared, out of groups in scope; billed
  nano-dollars correctly matched, out of all billed nano-dollars. Each target is all, with zero
  unexplained differences and zero unresolved identity candidates.
- **Output.** Usage and money tick and tie whenever requested.

## 5. Coverage numbers this flow reports

| Number | Start | Target | Pull request |
|---|---|---|---|
| Models with at least one dated price row | 1 of 75 | 72 of 72 with a price | 2 |
| Lines that call or name an old price function | 145 by search, 8 of them definitions | 0 calls outside the wrapper module | 5 to 7 |
| Kinds of place that refuse for unresolved price exposure without an evidenced cap exceedance | 11 (B3, items 1 to 11) | 0; warn and admit, except estimate-only paid batches wait for owner approval | 2, 5, 8 to 10 |
| Places that put zero in place of a price | 3 (B3) | 0 | 10 |
| Money settings read but not declared | 7 | 0 | 12 |
| Published plan facts confirmed on the provider's page | 0 | all | 12, then by hand |
| Buckets matched to a published limit | not known | all | 13 |
| Plan call writers that record an estimate | 0 of 10 (B2) | 10 of 10 | 16 |
| Changed text units with an agentic wording verdict, including statements without dollar glyphs | not measured | all; zero free-plan verdicts | 18 |
| Capture coverage per plan | not measured | reported at each close | 19 |
| Closed plan months with a residual of 0 | none closed | all | 19 |
| Catalogue prices checked against the provider's own page | not recorded | 72 of 72 | 21 |
| Catalogue prices also checked against an independent cross-check source | not recorded | 72 of 72 | 21 |
| Billed nano-dollars correctly matched to rows | not recorded | all per provider and month; an open unmatched amount fails | 23, 25 |
| Evidenced charge identities with exactly one real fee row; real fee rows carrying evidence | no fee row without an invoice import | all on both measures | 14 |
| Committed usage rows with linked money | no link | all | 3, 25 |
| Call-kind money rows with linked usage | no link | all | 4, 25 |
| Named tables with key, indexes and reference cardinality verified | not measured | all | owning schema PRs, 24 |
| Listed indexes with matching ordered columns and uniqueness | not measured | all | 24 |
| Call, day, plan-month and provider groups with zero unexplained difference | not measured | all | 25 |

The 145 is the sum of the four line counts in pull request 6. A walk of the syntax tree in that
pull request replaces it with an exact count of calls.

## 6. Not in this flow

- An accuracy claim for a provider with no accessible reading. Pull request 15 retains only
  sourced published-value estimates where a numeric basis exists and reports `no_reader`
  until aligned evidence exists; a missing numeric basis stays unresolved.
- Moving every setting into the one settings file. That belongs to the settings plan. This flow
  only declares what money code reads.
- A cap on estimated plan dollars. Decision 8 sets none.
- A structured signal that a call ran on paid overage. Pull request 23 records such usage as
  pending; finding it still rests on what each provider's tool reports.

## 7. Could not determine

- The exact number of writers of money rows, of callers of `delete`, and of batch submit paths.
  Each gate counts them by walking the source tree.
- The sites and tests marked B2 or B3 were taken from those notes and were not re-read here. A
  site cited without that mark was read.
- Whether each rollup table needs the new money columns (pull request 4 reviews all 8).
- Which of the 570 lines call a plan lane free. Pull request 18 judges them.
- Whether any provider supplies a finite image or search-unit count bound. Without finite
  evidence, pull request 8 applies the stated no-evidence cap rule.
- Whether `calls` holds one row per provider attempt. Pull request 3 has to settle it before it
  links usage rows to call records.
