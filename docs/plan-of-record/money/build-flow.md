# Money build flow

The order of work that takes the money data from what `data-dictionary.md` describes to
what `target-data-model.md` describes. It is a list of 26 pull requests, numbered 0 to 25.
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
   about two dozen such promises, and there are 26 pull requests.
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
| 2 | Dated price rows, looked up by instant | 0, 1 | 5, 6, 8, 11, 12, 21, 24 |
| 3 | Usage rows say their kind and keep unknown tokens unknown | 1 | 4, 15, 24 |
| 4 | Money rows carry real and estimated dollars | 1, 3 | 5, 8, 14, 16, 22, 24, 25 |
| 5 | Row writers price by the call's instant | 2, 4 | 7, 25 |
| 6 | Estimators and route inputs ask the cost function | 2 | 7 |
| 7 | Reports and remaining readers ask the cost function; the old arithmetic goes | 5, 6 | |
| 8 | Admit evidenced estimates within caps; handle no evidence explicitly | 2, 4 | 9, 10, 11 |
| 9 | Hold a paid batch whose price is only estimated | 8 | 10, 24 |
| 10 | Apply the same price-evidence rule on remaining surfaces | 8, 9 | |
| 11 | Record one estimated price row for a model the catalogue lacks | 2, 8, 23 | |
| 12 | Declare held plans in settings; publish plan facts in the catalogue | 2 | 13, 14, 15, 24 |
| 13 | Keep every plan limit reading | 12 | 15, 19, 24 |
| 14 | Open a plan month and post evidenced fee payments | 4, 12 | 16, 19, 23, 24 |
| 15 | Estimate each plan's weights and allowance | 3, 12, 13 | 16, 19, 24 |
| 16 | Price a plan call at its plan lane price | 4, 14, 15 | 17, 19, 20, 24, 25 |
| 17 | Compare routes at the plan lane price | 16 | 18 |
| 18 | Replace the wording that calls a plan lane free | 17 | |
| 19 | Close a plan month: true-up, uncaptured usage, unused part, identity, coverage | 13 to 16 | 20, 24, 25 |
| 20 | Show guarded savings as their own axis | 16, 19 | |
| 21 | Cross-check list prices and raise an alarm over 10% | 2 | 24 |
| 22 | History corrections keep the original | 4 | 23, 25 |
| 23 | Bill lines and matches; overage stays pending until billed | 14, 22 | 11, 24, 25 |
| 24 | Verify the schema contract for every named money table | 2, 3, 4, 9, 12 to 16, 19, 21, 23 | 25 |
| 25 | Reconcile usage and money on request | 4, 5, 16, 19, 22 to 24 | |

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
  the target model defines them. Metered kinds are priced from today's records. A plan call is
  priced from a positive, sourced provisional allowance until pull request 16. No caller yet.
- **Gate.** `tests/test_cost_of_usage_contract.py`. Leaving out each of the ten arguments is an
  error that names it (ten cases). Each invalid value is rejected. An unknown model with price
  evidence returns an estimate with a high end. With no dated price evidence for the model it
  returns the high-end estimate of decision 15, labelled estimated with the basis recorded as no
  direct evidence. An exact price gives low, high and amount equal.
  For every catalogue model with a price, the result equals today's `realtime_cost` and
  `batch_cost` for the same tokens. Fails before: the function does not exist.
  Coverage: models compared, out of 72 with a price. Each of the 3 without a shipped price
  returns an estimate when evidence exists, or the decision-15 high-end estimate labelled
  estimated with basis no direct evidence when it does not.
- **Output.** One function with a tested contract.
- **Leaves unchanged.** Every caller and every stored number.
- **Depends on** decision 1 (the `NOT_KNOWN` marker) and decision 5 (the bound). The plan kind
  receives its full lane price in pull request 16.

### 2. Dated price rows, looked up by instant

- **Source.** The packaged catalogue: 72 models with a single price, 1 of them with dated
  intervals, the fractions used to derive missing rates, and each price's source and check date.
- **Step.** Add `dated_price`, `dated_price_unit_rate`, `price_time_band` and
  `usage_unit_definition` to the catalogue and render today's prices into them. Each unit gets its
  own rate. A derived rate is marked derived. A start is an instant. Reading a source again
  changes `source_read_on` only. `cost_of_usage` reads these rows.
- **Gate.** `tests/test_dated_price_lookup_by_instant.py`. An instant inside a row's range returns
  that row. An instant before the first row returns the nearest later row with the label floor
  (fails before: the lookup raises, `store/reference_data/pricing.py:523-525`). Checking an
  unchanged rate again leaves its start where it was (fails before:
  `store/reference_data/catalog_price_authoring.py:60` together with `:114`). A band is chosen in
  the band's own time zone. A unit with no shipped rate follows the evidence order and gives an
  estimate if evidence exists, otherwise the decision-15 high-end estimate labelled estimated
  with basis no direct evidence; it never uses the input rate (fails
  before: `store/reference_data/pricing.py:587-589`).
  Coverage: models with at least one dated row, out of 72; rows with a source address, out of all
  rows.
- **Output.** Prices by instant, each with a source and a label.
- **Leaves unchanged.** The price of every catalogue model today. The parity cases of pull request
  1 still pass.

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
  merges them through a linked correction. A possible-duplicate pair counts once in every total
  and every receipt from the moment it is detected: the row with the stronger identity, a
  provider request id, counts, and the marked row is held out of all totals until adjudication
  merges it or releases it as a distinct call. Each writer creates the usage row and its first linked money
  row in one transaction; the commit check rejects a usage row without money. The database itself,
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
  `possible_duplicate` gap until evidence resolves it; the pair counts once in every total and
  every receipt. A receipt or ledger total that includes both rows of a possible-duplicate pair
  fails: the gate reports the count of possible-duplicate pairs and the count of totals that
  double-counted a pair, with a threshold of zero double-counted totals. Two requests in one
  batch give two rows. A failed money insert rolls the usage insert
  back (fails before: independent writers
  can leave an orphan). A direct insert of a call-kind money row with an empty usage link is
  refused by the database, and a direct insert of a usage row whose money never commits is refused
  at commit (fails before: no constraint exists, so both one-sided rows commit). A served plan
  call whose usage and money rows did not commit does not return as a silent success: the
  uncommitted write is queued for retry, and a call whose rows still did not commit after the
  retry is a loud recording failure, not served text with no ledger rows (fails before: the lane
  writer swallows the recording error and returns the served text,
  `generate/execution/adapters.py:2132` and `:2142-2143`).
  Coverage: writers that add a usage row, out of all writers found by
  walking the source tree; committed usage rows with linked money, out of all committed usage
  rows; batch requests with retained identities, out of all batch requests; served calls whose
  rows commit, out of served calls. Every target is all. A retry exhaustion fails the last
  measure and raises a loud recording failure.
- **Output.** Usage with a kind and honest counts.
- **Leaves unchanged.** `calls` and all its columns. `calls.cost` stays real metered dollars, so
  caps per intent do not move (`store/call_corpus/calls.py:985-1008`).
- **Depends on** decision 10.

### 4. Money rows carry real and estimated dollars

- **Source.** `spend_events` (`store/money_ledger/ledger.py:130-262`), the one kind mapping
  (`manage/admission/budget.py:470-513`), and `cost_of_usage`.
- **Step.** Add the columns of section 6.3 of the target model. The kind mapping fills them from
  `cost_of_usage` for metered calls. The older money columns are still written, so every reader of
  today keeps working. A known external charge with no forecast uses `forecast_not_made` on the
  estimated side. Each rollup table is checked for whether it needs the new columns. Install
  the new `spend_events` indexes in this migration.
- **Gate.** `tests/test_money_row_real_and_estimated.py`. Every new row has an amount or a named
  state on each side (fails before: one amount per row, `store/money_ledger/ledger.py:315-319`).
  A metered call with an exact price has the real state `computed` and the label exact. One with
  an estimated price has the real state `pending`, an estimate, a low and a high (fails before: no
  money column at all, `manage/admission/budget.py:507-509`). No sum helper adds the estimated or
  API-price columns into a real total (the column lists at `store/money_ledger/ledger.py:289-291`).
  A known remote charge with no prior forecast has real amount and `forecast_not_made`, and an
  empty estimated amount; a zero estimate fails this case.
  Coverage: writers of money rows that fill the new columns, out of all writers found by walking
  the source tree; rollup tables reviewed, out of the 8 named in the dictionary; call-kind money
  rows with matching usage, out of all call-kind money rows, target all (fails before: no link).
- **Output.** Two honest sides on every new row.
- **Leaves unchanged.** Old rows. Today's totals. `est_chat_usd` is still written.
- **Depends on** decision 2.

### 5. Row writers price by the call's instant

- **Source.** The writers that price a row after the fact: the two rate stamps
  (`store/call_corpus/calls.py:37-54`, `store/money_ledger/ledger.py:492-508`), the transcript
  miner (`generate/spend_capture/claudecode.py:276-293`), the lane value stamp
  (`store/reference_data/lane_stamp_pricing.py:4-12`), and reprice
  (`manage/admission/budget_unpriced.py:20-30`).
- **Step.** Each asks `cost_of_usage` with the row's own instant and records the price row used.
  A mined turn that cannot be priced exactly is recorded with a labelled estimate when evidence
  exists, otherwise with the decision-15 high-end estimate labelled estimated with basis no
  direct evidence; it is never skipped.
- **Gate.** `tests/test_row_writers_price_at_call_instant.py`. A row dated before a price change
  gets the older price (fails before: today's price is used,
  `store/money_ledger/ledger.py:492-508`, `generate/spend_capture/claudecode.py:278`). A mined
  turn with an unknown model is recorded with an estimate when evidence exists, or the named
  unpriced state otherwise (fails before: skipped at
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
  old call fails. Fails before: the count is above zero. The parity cases still pass.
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
- **Step.** With inexact price evidence, the gate checks dollar caps against the high end and
  records a labelled estimate. An unpriced image or search unit with no finite high end has no
  price evidence for this decision. With no dated price evidence for the model, the call gets the
  high-end estimate of decision 15: labelled estimated, with the basis recorded as no direct
  evidence, taken from the first source that exists in the decision's order. An uncapped call is
  admitted with a warning, and its row carries that estimate with its label and basis, never a
  zero or blank amount. A dollar-capped call is refused with a message that states the high-end
  estimate and names how to set a price; admitting a capped call because the high-end estimate
  fits inside the cap is not enabled and would need a new owner ruling. When a dated price is
  learned later, the row is re-priced under the correction rule (decision 12). Where the token
  count itself is unknown, the unknown-token rule still governs.
- **Gate.** `tests/test_unknown_price_admits_with_high_end.py`. An unknown model under a cap that
  covers the high end is admitted and recorded (fails before: refused whenever a covering cap
  exists, `manage/admission/gate.py:1772-1773`). An image on a model with no counting rule is
  admitted when finite evidence gives a high end within the cap (fails before: refused,
  `manage/admission/gate.py:1790-1798`). A high end above the cap is refused and the cap is named.
  An image or search unit with no finite high end is refused under a dollar cap and admitted
  without one, with the named warning and the decision-15 estimate on its row. The gate fails
  when an admitted call has no amount, a zero amount, or no recorded basis: admitted calls with
  no amount, with a zero amount, or with no recorded basis are each counted, threshold zero. The
  request path makes no model call.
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
  time. An approved batch is submitted with caps checked at the high end.
- **Gate.** `tests/test_batch_price_approval_hold.py`. A batch with an estimated price is neither
  submitted nor refused: it waits (fails before: refused). Approving submits it. A hold approved
  while its high end is above a cap is not submitted: submission checks the high end against the
  caps again and refuses, naming the cap (fails before: approval submits with no cap check). A
  paid batch with no dated price evidence for the model carries the decision-15 high-end
  estimate, labelled estimated with basis no direct evidence, and waits for explicit approval; it
  cannot be approved or submitted under a dollar cap, and the refusal states the high-end
  estimate and names how to set a price, because admitting a capped batch on that estimate is not
  enabled and would need a new owner ruling. An approval record cannot turn an unknown bound into
  a pass. A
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
- **Step.** Each uses the available estimate and its high end. A call with no dated price
  evidence for the model gets the decision-15 high-end estimate, labelled estimated with basis no
  direct evidence: a dollar-capped call is refused with a message that states the estimate and
  names how to set a price; an uncapped call is warned and admitted, and its row carries the
  estimate with its label and basis, never a zero or blank amount. A place that returned zero
  returns that estimate with its label and basis. A diagnostic reports the same state.
- **Gate.** `tests/test_unknown_price_other_surfaces.py`. One case per B3 item and per zero place.
  Each fails before with a refusal, a raised error or a zero.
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
  recorded, the estimate is reconsidered: a linked correction replaces it under decision 12, so a
  weaker estimate never persists against first-ranked evidence.
  "The closest model" is judged by a model, after an estimate of what that judgement
  costs, and is recorded once. Later calls use the row.
- **Gate.** `tests/test_estimated_price_row_for_unknown_model.py`. The second call for the same
  unknown model uses the recorded row. The judgement runs at most once per model. The request
  path makes no model call. A later shipped row takes over. A row recorded from the public price
  list is reconsidered when a bill line for that model arrives, and the bill-line evidence wins
  (fails before: no such row is ever
  recorded, and one path returns 0.0 (`store/reference_data/pricing.py:612-622`)).
  Coverage: models seen without a shipped price and with usable rate evidence that have an
  estimated row, out of all such models; target all. Models with no direct rate evidence carry
  the decision-15 high-end estimate, labelled estimated with basis no direct evidence, and do not
  enter that denominator.
- **Output.** A lasting, labelled price for an unknown model.
- **Leaves unchanged.** Shipped prices.

### 12. Declare held plans in settings; publish plan facts in the catalogue

- **Source.** The published plan facts gathered for this plan, each to be re-read on the
  provider's own page. The settings list (215 declared settings). The 7 settings that money code
  reads without a declaration (dictionary S1-a).
- **Step.** Declare `held_plans` in the settings list. Add `published_plan`,
  `published_plan_limit`, versioned `plan_limit_model_scope` and `plan_usage_weight` to the shipped
  catalogue. Each fact carries its source, the date it was read and an empty confirmation date.
  Declare or remove the 7 undeclared settings.
- **Gate.** `tests/test_held_plans_and_published_plan_facts.py`. Every setting that money code
  reads is declared (fails before: 7 are not). A published fact with no source or no read date is
  rejected. A scope is keyed by limit version and model; changing a promotion's scope preserves
  both versions and selects the version at the call instant. A zero-fee held plan declaration is
  accepted (decision 14): no plan lane price, no plan token price and no plan call amount is
  written for it, never zero, and its calls are shown only as value at API prices labelled free
  tier. No shipped file holds a fee the user pays.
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

### 14. Open a plan month and post evidenced fee payments

- **Source.** `held_plans`. The built-in assumed plans
  (`analyze/spend_reporting/receipt_tally.py:901-914`).
- **Step.** Add `plan_period`. A background step opens each billing month with an expected fee
  labelled estimated. A minimal invoice-line or recorded-payment evidence intake precedes
  posting. An invoice and a recorded payment for the same charge resolve to one stable
  `payment_evidence_id` before insertion; differing source IDs require evidence-backed agentic
  review, and an ambiguous second item remains open without a second real row. Only that charge
  identity posts one real `plan_fee_charge` on the evidence date; a failed card charge posts none.
  A longer term allocates the one payment in whole nano-dollars:
  equal base shares and the last month takes the remainder. `plan_period.fee_money_row_id` links
  its funded months to the row. Pull request 23 expands the evidence intake into reconciliation.
- **Gate.** `tests/test_plan_fee_row_per_period.py`. One invoice line or recorded payment gives
  exactly one real fee row, also when the step runs twice. An invoice followed by its recorded
  payment retains one row; ambiguous identity remains open and never posts another row (fails
  before: there is no fee row without an invoice import). A declaration without payment evidence
  gives only an expected fee, even after a failed payment. A yearly payment is real once and its
  monthly nano-dollar shares sum exactly
  to that payment, with the remainder in the last month; twelve real rows fail. With no plan
  declared, no assumed amount enters the real total (fails before:
  `analyze/spend_reporting/receipt_tally.py:785`, `:822-823`).
  Coverage: evidenced charge identities with exactly one real fee row, out of invoice lines and
  recorded payments for plan fees; real fee
  rows with payment evidence, out of real fee rows; term allocations summing to their payment,
  out of payment terms. Every target is all.
- **Output.** One real fee row per payment, and a plan month funded for every month of the term.
- **Leaves unchanged.** Full bill-line matching, until pull request 23.
- **Depends on** decisions 3 and 11.

### 15. Estimate each plan's weights and allowance

- **Source.** `plan_limit_reading`, `call_usage`, `plan_usage_weight` and API prices.
- **Step.** Add `plan_allotment_estimate`. Weights: published, else the ratio of API prices, with
  the method recorded. Allowance: section 8.2 of the target model. The separate API-price
  policy denominator is never called capacity evidence. Choose the capacity limit.
  Retire the median estimate (`analyze/treasury/lane_economics.py:135-143`) and the reading of a
  window's length from words in its label (`:50-51`, `:172-182`).
- **Gate.** `tests/test_plan_allotment_estimate.py`. Fixture windows with distinct consumption
  fractions yield their implied capacity, not their median. A window that moved less than the
  minimum is not used alone. A confirmed published allowance wins. With no reading the method is
  `closest_plan` or `configured_initial`, with its source. The estimate is never below the units
  seen in one window. An API-price policy denominator cannot pass as proved capacity; without an
  equivalent API rate it is unavailable.
  Fails before: the function does not exist and the existing estimate takes the median.
  Coverage: held plans with a sourced positive pricing allowance, out of all declared held
  plans; threshold all. The report splits published, measured, closest-plan and configured
  initial methods rather than counting only the first two.
- **Output.** A versioned allowance per limit, with its method.
- **Leaves unchanged.** Every price on a row. Nothing uses the estimate yet.
- **Depends on** decision 5.

### 16. Price a plan call at its plan lane price

- **Source.** `plan_period`, `plan_allotment_estimate`, weights, the writers of plan call records
  (10 in B2, see pull request 3) and the miners.
- **Step.** `cost_of_usage` prices a plan call by section 8.1 of the target model. Each plan call
  row gets its estimate, its price row and its API-price value. Its real state is
  `covered_by_plan_fee`. A declared zero-fee plan has no plan lane price (decision 14): its call
  rows record their tokens and the value at API prices labelled free tier, and no plan token
  price and no plan call amount is written, never zero. A token type the provider publishes as
  not counted against the plan is priced at the plan's ordinary rate for its direction (decision
  16), so a call consisting only of published not-counted units still receives the positive
  `zero_weight_call_floor` estimate and never a zero plan price. Each such call row records that
  the provider publishes the token type as not counted and the weight actually applied, where 1.0
  means the ordinary rate. The applied weight is a dated catalogue value per plan and token type,
  with an effective date and a source, changed only through the one catalogue door with history
  kept; changing it re-prices earlier rows only under the correction rule (decision 12). The
  month-end true-up absorbs the difference meanwhile.
- **Gate.** `tests/test_plan_lane_price_never_zero.py`. Every plan call with counted tokens gets
  a positive estimate, including a call consisting only of published not-counted units, priced
  at the plan's ordinary rate for its direction (decision 16) (fails before: a cost of 0.0
  and no estimate, `generate/execution/adapters.py:2135-2140`). Fixture calls independently exercise fresh input,
  cached input, cache write and output rates. The off-peak band is applied in the band's
  zone. A row with a published not-counted token type that lacks the not-counted note or the
  applied weight fails the gate: such rows are counted, threshold zero. A declared zero-fee plan
  writes no plan lane price, no plan token price and no plan call amount; its call rows carry the
  tokens and the API-price value labelled free tier, never a zero amount. A plan with a sourced
  provisional allowance has a positive estimated price. Its estimated amount never enters real
  totals.
  Coverage: plan call writers that record an estimate, out of 10.
- **Output.** Rule 4 holds on every plan call.
- **Leaves unchanged.** Real totals, caps and `calls.cost`.
- **Depends on** decisions 8, 14 and 16 (owner rulings, 2026-12-23).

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
- **Gate.** `tests/test_route_compare_at_lane_price.py`. No route option reports a cost of zero
  for a plan call with counted tokens (fails before: 0.0 at
  `manage/routing/route_economics.py:193-208`). A plan with unused allowance is not ranked as
  free. Each existing test that pins an old number (B2 lists them) is judged against the rules,
  then changed, or kept with a reason.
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
  is reworded to say "plan lane, at its estimated price". The documents get the same pass.
- **Gate.** `tests/test_no_zero_dollar_lane_wording.py`. Every changed text unit in source and
  money documents has a stored verdict, and zero units have the verdict "calls plan usage free".
  A new or changed unit without a verdict fails. The fixture sentence "Plan calls are free while
  quota remains" fails even though it contains no amount. Fails before: no verdict is stored.
  Coverage: reviewed changed text units, out of all changed text units, target all; units with
  a free-plan verdict, target zero. The 570 historic amount lines are included, not the search
  boundary.
- **Output.** Words that match the numbers, and a guard on new text.
- **Leaves unchanged.** Behaviour.

### 19. Close a plan month

- **Source.** Plan calls, readings, the closing allowance and `plan_period`.
- **Step.** Add `plan_period_close` and one capability that closes a plan month, as section 8.3 of
  the target model defines it. It waits for the last window to end, prices the plan month's calls
  at the closing allowance, writes true-up, uncaptured and unused rows when evidence resolves
  them, or a `plan_fee_remainder` when it does not. A trailing rolling reading cannot establish
  usage in a shorter final stretch; the close records `rolling_unresolved`. It checks the
  arithmetic identity to the nano-dollar, locks the month and reports capture coverage.
- **Gate.** `tests/test_plan_period_close_identity.py`. Parameterized fixture months close with
  true-up, uncaptured and unused rows and a zero residual (fails before: nothing closes a plan
  month). The final component takes the nano-dollar rounding remainder. A close before fee
  evidence reports `fee_evidence_state = expected`; later invoice or payment evidence adds a
  linked correction and reports `evidenced`. A crossing rolling window with only a trailing reading produces
  `rolling_unresolved`, no claimed per-stretch used or unused amount, and a remainder row even
  when its arithmetic residual is zero. A window with no reading gives `no_reading` and one
  remainder row. Closing twice
  changes nothing. Over many generated plan months the parts always add up to the fee and none is
  negative.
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

### 20. Show guarded savings as their own axis

- **Source.** `api_price_value_usd`, `savings`, `decisions`, the receipt and `INTENT.md`.
- **Step.** The receipt and the reports keep the axes separate and never add one into another:
  real dollars in their named components, estimated dollars, and guarded savings, measured plus
  counterfactual, as their own third axis. The API-price value of plan usage is a different
  figure with its own label; it is never shown as guarded savings and never summed with it.
  Avoided overage is recorded with its own
  `saving_kind` and is never added to guarded savings or API-price value.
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
  change to real dollars or to a closed period needs a dry run and an explicit yes. A better
  estimate for an open row is a linked row.
- **Gate.** `tests/test_history_correction_keeps_original.py`. After each of the three flows the
  original rows are still there and the audit chain verifies (fails before: the rows are gone and
  the audit line has no old value, `store/money_ledger/ledger.py:1789-1791`). A change to a locked
  period without a dry run and a yes is refused.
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
  bill line proves it. A difference between bills and rows stays open with its amount and fails
  reconciliation. Every match is recomputed from the current bill and row amounts.
- **Gate.** `tests/test_bill_line_match.py`. An import keeps its lines. A fee line turns the fee
  row's state to `billed`. An overage window without a bill has no real amount (fails before:
  booked as real dollars, `generate/spend_capture/claudecode.py:645-700`). A difference is stored
  as open and fails the match gate. A match recorded with a wrong amount fails with its recomputed
  difference, even when an old match row says complete.
  Coverage: billed nano-dollars correctly matched to rows, out of all billed nano-dollars, per
  provider and month; threshold all. An open gap counts as unmatched. A fixture with an
  unmatched part of a bill fails below the threshold.
- **Output.** Rules 5D and 11K hold.
- **Leaves unchanged.** The calendar-month statement.

### 24. Verify the schema contract for every named money table

- **Source.** The index and supporting-table matrices in the target model and the schema migrations in pull requests 2,
  3, 4, 9, 12 to 16, 19, 21 and 23.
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
- **Output.** Every named money-plan table and tested model contract has a verified schema and gate.

### 25. Reconcile usage and money on request

- **Source.** The usage and money invariant and six checks in the target model's “Tick and tie”
  section, including linked corrections and bill matches.
- **Step.** A reconciliation request checks both orphan directions and compares independently
  computed real, estimated and API-price-value vectors per call, day, plan month and provider.
  The report includes the checked scope, counts, sums, differences and row identifiers. An
  unexplained difference fails the request; it is never dismissed as rounding.
- **Gate.** `tests/test_usage_money_tick_and_tie.py`. Inject one orphan in each direction and one
  amount difference at each aggregate level into a copied fixture database; each produces a
  failure identifying the offending rows and scope. An injected `bill_match` row with a wrong
  `matched_usd` amount produces a failure that names the match and the correct amount. A
  corrected row chain and an estimated
  overage pass without moving estimate into real dollars. Every imported bill period is checked
  even without a manual reconciliation request. An unresolved `possible_duplicate` identity
  fails reconciled coverage. Fails before: no reconciliation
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
| Kinds of place that refuse solely for an inexact price despite finite evidence and a fitting cap | 11 (B3, items 1 to 11) | 0; no-evidence dollar-capped refusals remain required | 2, 5, 8 to 10 |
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

- Measured weights (rule 4B, second option). The model stores them. The method needs months of
  readings and is not designed yet.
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
