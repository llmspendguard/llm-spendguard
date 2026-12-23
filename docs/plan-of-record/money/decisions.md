# Money decisions

Decided 2026-12-23. The 13 agreed money rules are restated in [the target model](target-data-model.md). All 12 choices were decided yes.

| # | Decision | Consequence |
|---|---|---|
| 1 | A caller may explicitly pass `NOT_KNOWN` for service tier, context length, region, plan or account. | An omitted argument remains an error; an explicit unknown yields a labelled estimate and range when price evidence exists. If a unit has no sourced rate, decision 15 records `rate_not_known` and leaves the total unresolved. |
| 2 | A metered charge computed from an exact price and provider-reported usage counts as real dollars before billing. | Its state is `computed` until a bill line proves it and changes the state to `billed`. The headline recognition basis is open question M3. |
| 3 | A plan month is its billing period; a longer-term charge is real only with invoice-line or recorded-payment evidence. | Divide the evidenced charge into whole nano-dollars across the affected months; the last month takes the remainder. Before charge evidence, each month shows an expected fee labelled estimated. The headline recognition basis is open question M3. |
| 4 | A limit window crossing a plan-month boundary is divided by time. | The earlier month waits for the window to end before close; both months receive their exact shares. |
| 5 | Owner ruling R-A (2026-12-23): estimate plan allotment from the provider's own fraction-used reading and usage covering that same interval: used units divided by the fraction used. Improve the estimate as readings arrive. | The API-price comparison never changes allotment. For a positive-fee plan, build the simple lane price first: the applicable fee share divided by the evidence-based allotment, including a sourced provisional allotment before readings exist. Its price may vary with how much of the plan remains in the week and month. A later, named optimal-routing step can use remaining capacity, reset times and expected demand. Keep the simple price and the later optimization distinct. |
| 6 | The receipt's second figure is plan usage at plan lane prices. | The API-price value of plan usage is its own separately labelled figure. Guarded savings contains measured and counterfactual kinds only. Avoided overage has its own kind and is never added to either figure. Old rows retain their original interpretation. |
| 7 | A local price command or override cannot replace a shipped list price. | Local entries hold negotiated rates or labelled estimates for models without a shipped price. |
| 8 | Booked real spend counts real dollars only. | Prospective admission also counts the bounded exposure of pending real charges. A plan call covered by its fee does not consume a dollar cap; its plan limits still govern admission. Pending exposure never enters booked real totals. |
| 9 | An unapproved held paid batch expires after the configured interval. | Expiry is a declared setting and prevents a stale hold from submitting. |
| 10 | Usage has its own table and money stays in `spend_events`. | Each usage row and its money rows are written atomically, linked in both directions, indexed, and required to tick and tie. |
| 11 | Built-in assumed plans are removed. | An undeclared plan has no real fee row; its usage still receives a labelled estimate. |
| 12 | Every historical correction requires an explanation, dry run and explicit owner approval (2026-12-23 history ruling). | Preserve the original and add a linked correction, including when better evidence changes an open estimate. No automatic historical rewrite or correction is allowed. |
| 14 | A plan with a zero fee can be declared (owner ruling, 2026-12-23). | It has no plan lane price, because there is no fee to divide. Its calls record their tokens, and their use is shown only as value at API prices, a separate figure rather than savings, labelled free tier. No plan token price and no plan call amount is written for such a plan: a field that does not apply stays empty with the stated reason free tier and never writes zero. The never-zero rule applies to every plan with a positive fee. The fee identity is not computed for a zero-fee plan. |
| 15 | A call with no direct price evidence uses the best sourced rate for each priced unit (owner ruling, 2026-12-23). | Search the same model at another dated source, then the same provider, direction and row kind, then the dated catalogue. These are policy proxies, not proven upper bounds. If a unit still has no sourced rate, mark `rate_not_known`, list unpriced units and show only the evidenced priced subtotal, with no total. An uncapped call is admitted with a warning. A dollar-capped call is refused when its prospective exposure has no finite bound. A paid batch waits for evidence and approval. A later price leads to a correction only under decision 12. |
| 16 | A token type the provider publishes as not counted against the plan is priced at the plan's ordinary rate for its direction (owner ruling, 2026-12-23). | Each such call row records that the provider publishes the token type as not counted and the weight actually applied, where 1.0 means the ordinary rate. The applied weight is a dated catalogue value per plan and token type, with an effective date and a source, changed only through the one catalogue door with history kept. Changing it re-prices earlier rows only under decision 12, and the month-end true-up absorbs the difference meanwhile. Separate consumption and fee-allocation weights are open question M5. |

## Open questions for the owner

1. **M2 — When credits are bought, should that purchase count as cash paid then, with later credit use shown as incurred cost separately?** Recommend yes: it prevents purchase and consumption from becoming two cash charges.
2. **M3 — Should the headline “real dollars” follow costs incurred, even before payment, with cash paid shown separately?** Recommend yes: it preserves decision 2’s computed API charges while giving payments an unambiguous date.
3. **M5 — Should plan usage have separate weights for how fast it uses the provider’s allowance and how the plan fee is spread?** Recommend yes: fit consumption weights to provider readings, starting from published token economics; keep fee-allocation weights separately by token kind, model and reasoning level.
4. **M10 — For a shared plan, should its fee follow measured use across beneficiaries and independent pools, with unused cost left unassigned?** Recommend yes: the allocated shares can then be checked against the single fee without inventing use.
5. **M23 — Should the 02:00–06:00 waiting rate follow a configured account time zone or each computer’s local time zone?** Recommend the configured account zone: one decision then has the same waiting value on every machine.

## Questions the inputs could not determine

- What live settings, state files and databases contain, including held plans, historical kinds and reader output. They were not read.
- Which reader bucket maps to each published limit, whether each reported fraction is rounded or cut, and whether all intended readers are wired in.
- Whether one provider request appears in both direct call capture and transcript mining; whether a `calls` row represents one provider attempt; and whether batch usage is recorded per request or per job.
- Whether any plan lacks a limit that covers all models. If so, fee allocation between pools needs a rule.
- How each provider signals paid overage for a specific call.
- Whether every image token rule has a finite upper count when image size is unknown.
- How measured token-type weights can be inferred from readings when published weights are absent.
- The meaning of `lane_token_cost_maxima`, the columns and new-money needs of each rollup, and the exact writer, delete-caller and batch-submit counts. The build gates must enumerate these.
- Which existing zero-dollar descriptions actually call a plan lane free. They require semantic review.
- Whether the proposed rolling-window close rule agrees with actual provider readings.
