# Money decisions

Decided 2026-12-23. The 13 agreed money rules are restated in [the target model](target-data-model.md). All 12 choices were decided yes.

| # | Decision | Consequence |
|---|---|---|
| 1 | A caller may explicitly pass `NOT_KNOWN` for service tier, context length, region, plan or account. | An omitted argument remains an error; an explicit unknown yields a labelled estimate and range when price evidence exists. With no dated price evidence it follows decision 15: a high-end estimate labelled estimated with the basis recorded as no direct evidence. |
| 2 | A metered charge computed from an exact price and provider-reported usage counts as real dollars before billing. | Its state is `computed` until a bill line proves it and changes the state to `billed`. |
| 3 | A plan month is its billing period; a longer-term charge is real only with invoice-line or recorded-payment evidence. | Divide the payment into whole nano-dollars across the affected months; the last month takes the remainder. Before payment evidence, each month shows an expected fee labelled estimated. |
| 4 | A limit window crossing a plan-month boundary is divided by time. | The earlier month waits for the window to end before close; both months receive their exact shares. |
| 5 | The API-price comparison is a pricing policy, not evidence of provider capacity. | Record any policy adjustment separately from the evidence-based allowance. Without an equivalent API rate the adjustment is unavailable. |
| 6 | The receipt's second figure is plan usage at plan lane prices. | The API-price value of plan usage is its own separately labelled figure. Guarded savings contains measured and counterfactual kinds only. Avoided overage has its own kind and is never added to either figure. Old rows retain their original interpretation. |
| 7 | A local price command or override cannot replace a shipped list price. | Local entries hold negotiated rates or labelled estimates for models without a shipped price. |
| 8 | Dollar caps count real dollars only. | A plan call does not consume a dollar cap; its plan limits still govern admission. |
| 9 | An unapproved held paid batch expires after the configured interval. | Expiry is a declared setting and prevents a stale hold from submitting. |
| 10 | Usage has its own table and money stays in `spend_events`. | Each usage row and its money rows are written atomically, linked in both directions, indexed, and required to tick and tie. |
| 11 | Built-in assumed plans are removed. | An undeclared plan has no real fee row; its usage still receives a labelled estimate. |
| 12 | Better evidence may add a linked correction to an open estimate automatically. | Changes to real dollars or a closed period still require a dry run and explicit approval; the original remains. |
| 14 | A plan with a zero fee can be declared (owner ruling, 2026-12-23). | It has no plan lane price, because there is no fee to divide. Its calls record their tokens, and their use is shown only as value at API prices, the separate savings figure, labelled free tier. No plan token price and no plan call amount is written for such a plan: a field that does not apply stays empty with the stated reason free tier and never writes zero. The never-zero rule applies to every plan with a positive fee. The fee identity is not computed for a zero-fee plan. |
| 15 | A call with no direct price evidence gets a high-end estimate labelled estimated, with the basis recorded as no direct evidence (owner ruling, 2026-12-23). | The rate comes from the first of these that exists: the same model's rate from any other dated source; the highest dated rate for the same provider, direction and row kind on that date; the highest dated rate in the catalogue for that direction and row kind on that date. With no dollar cap the call is admitted with a warning, and its row carries the estimate with its label and basis, never zero and never blank. Under a dollar cap the call is refused, and the refusal states the high-end estimate and names how to set a price; admitting a capped call because the estimate fits inside the cap is not enabled and would need a new owner ruling. A dated price learned later re-prices the row under decision 12. Where the token count itself is unknown, the unknown-token rule still governs. |
| 16 | A token type the provider publishes as not counted against the plan is priced at the plan's ordinary rate for its direction (owner ruling, 2026-12-23). | Each such call row records that the provider publishes the token type as not counted and the weight actually applied, where 1.0 means the ordinary rate. The applied weight is a dated catalogue value per plan and token type, with an effective date and a source, changed only through the one catalogue door with history kept. Changing it re-prices earlier rows only under decision 12, and the month-end true-up absorbs the difference meanwhile. |

## Open questions for the owner

None open as of 2026-12-23.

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
