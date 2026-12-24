# Money data dictionary

Every place where llm-spendguard keeps a money fact today: prices, plan fees and limits, usage
readings, call rows, money rows, caches and settings. One entry per place.

- Read against this worktree (commit `d3f16262`). Nothing in the repository was changed.
- Paths are relative to `src/spendguard/` unless they start with `tests/`, `docs/` or `specs/`.
- "Home" means the tool's home directory (`config_store.py:15-16`).
- Each entry gives: Where, Grain, Columns or keys, Written by, Read by, Does not cover, Defects.
- A meaning marked (D) is stated by a docstring, a comment or a setting description. A meaning
  marked (I) is inferred from the name or from the code that uses it.
- "Rule N" means one of the 13 agreed money rules, restated in `target-data-model.md`.
- A citation that starts with a colon, such as `:150`, continues in the file named just before it.
- A plan call is a call served by a subscription plan. A metered call is billed per token.

## 1. Coverage: what was read, and how

**Read whole.** `store/reference_data/pricing.py`, `catalog_schema.sql`,
`catalog_price_authoring.py`,
`sync.py`, `refresh.py`, `lane_stamp_pricing.py`, `lane_registry.py`;
`analyze/treasury/lane_economics.py`, `lane_value.py`, `overage.py`;
`analyze/spend_reporting/close.py`; `generate/spend_capture/plan_usage_basis.py`.

**Read in part** (only these line ranges):

| File | Lines read |
|---|---|
| `store/money_ledger/ledger.py` | 1–390, 484–513, 745–1079, 1338–1362, 1760–1852 |
| `store/call_corpus/calls.py` | 1–120, 425–534, 596–869, 985–1010 |
| `store/reference_data/model_catalog.py` | 1–47, 259–388, 440–562, 646–685, 740–826, 1073–1113 |
| `analyze/spend_reporting/receipt_tally.py` | 1–160, 320–450, 720–842, 893–941 |
| `store/configuration/config_schema.py` | 146–287, 480–511, 962–977, 1056–1067, plus a parse of all 215 declared settings by section and key |
| `store/configuration/config_store.py` | 1–60, 380–397, 620–659, 1280–1335 |
| `platform/lanes.py` | 612–711 |
| `manage/admission/budget.py` | 47–126, 436–534 |
| `manage/admission/gate.py` | 1762–1831 |
| `manage/admission/budget_unpriced.py` | 18–50 |
| `manage/admission/plan_admission.py` | 94–113 |
| `manage/routing/lane_balance.py` | 228–312 |
| `manage/routing/route_economics.py` | 1–30, 48–70, 112–134, 188–210 |
| `manage/routing/route_horizon.py` | 128–140 |
| `manage/routing/best_value.py` | 172–192 |
| `generate/execution/adapters.py` | 2108–2155 |
| `generate/execution/subscription_exec.py` | 40–50, 120–182, 236–276 |
| `generate/execution/price_identity_judge.py` | 1–40, 97–220 |
| `generate/spend_capture/claudecode.py` | 236–305, 588–707, 846–928 |
| `analyze/measurement/guard.py` | 76–93, 120–160, 384–483 |
| `analyze/reconciliation/truth.py` | 1–68 |
| `analyze/reconciliation/ledger_sync.py` | 217–276 |

**Read as packaged data, with a read-only script.** `store/reference_data/model_catalog.json` and
`catalog_seed.sql`. The counts are in entry P1.

**By search only** (names, table definitions, counts of call sites; bodies not read). Every
`CREATE TABLE` statement in the source tree. The module headers of `analyze/treasury/balances.py`,
`lane_quota.py`, `lane_quota_cost.py`, `subscription_headroom_surfaces.py`,
`store/reference_data/request_billed_bound.py` and `money_scale.py`. The table definitions in
`analyze/cost_estimation/calibrate.py`, `provider_tokens.py`, `store/call_corpus/routing_audit.py`,
`store/reference_data/models.py`, `generate/execution/batch_tracker.py`,
`manage/admission/bulkgate.py`. The rollup table names in `store/money_ledger/`.

**Taken from two earlier grounding reports without re-reading here.** The reports were made for
this plan at the same release and are kept outside the repository. Items taken from them are marked
(B2: plan lane prices) or (B3: missing-price refusals). They cover: the transcript miners
`generate/spend_capture/codex.py` and `chat.py`; the usage readers of five of the six plan lanes;
`manage/routing/route_utility.py`; `analyze/learning/advise.py`; the refusal sites in `gate.py`
outside lines 1762–1831, in `generate/execution/submit.py`, `embeddings.py`,
`interface/crossllm.py`, `interface/mcp_server.py` and others; the image token rules; the tests
that pin numbers.

**Not read.** The live home directory: settings, state files and databases. Every statement about
what a live store contains is "could not determine". This document describes structure, not
contents.

## 2. Map

| Id | What | Where | Kind |
|---|---|---|---|
| P1 | Packaged model catalogue with prices | package files | record, shipped |
| P2 | Local catalogue layer and old overlay | home | record, per machine |
| P3 | Copy of the LiteLLM price list | home | cache used as a price |
| P4 | Price table in memory and the price functions | process memory | derived |
| P5 | Rates stamped on rows | ledger database | record |
| P6 | Price checks against other sources | none (printed) | not stored |
| P7 | Model facts and image token rules | insights database, package file | record |
| F1 | Plan fee settings | `config.json` in home | settings |
| F2 | Lane registry | source code | code |
| F3 | Plan limits | no store | missing |
| R1 | Usage readers | provider tools, read live | source |
| R2 | Latest reading per lane | state file in home | cache |
| R3 | Reading samples for the allowance estimate | state file in home | evidence, cut short |
| R4 | Largest measured token cost per lane | state file in home | could not determine |
| R5 | Overage signals | cache files | cache |
| R6 | Prepaid balances | cache file in home | cache |
| C1 | `calls` table | ledger database | record |
| M1 | `spend_events` table | ledger database | record |
| M2 | `spend_audit`, `ledger_locks` | ledger database | record |
| M3 | Spool of failed money writes | files | record |
| M4 | `savings` table | ledger database | record |
| M5 | `decisions` table | ledger database | record |
| M6 | `cost_predictions` table | ledger database | record |
| M7 | Batch gate tables | ledger database | record |
| M8 | Provider totals by day | computed on demand | not stored locally |
| K1 | Receipt cache | cache file in home | cache |
| K2 | Rollup tables | ledger database | cache |
| S1 | Caps and other money settings | `config.json` in home | settings |

## 3. Prices

### P1. Packaged model catalogue

- **Where.** `store/reference_data/model_catalog.json` is the authored file. It is rendered to
  `catalog_seed.sql`. At run time the code uses a shipped `catalog.sqlite` build file, or builds the
  same database in memory from the seed (`model_catalog.py:518-549`). Schema: `catalog_schema.sql`.
- **Grain.** One row per model id in table `models`. 75 rows.
- **Columns** (`catalog_schema.sql:3-22`).
  - `id` (D): the model id. Primary key.
  - `provider` (D): one provider, required.
  - `price` (D): one JSON object with `in_`, `out`, `cached_in`, `batch_in`, `batch_out`, optional
    `batch_cached_in`, `source`, `verified`. Rates are US dollars per 1,000,000 tokens
    (`pricing.py:65`).
  - `price_intervals` (D): a JSON list of the same fields with `valid_from` and `valid_until`.
    These are calendar dates. The start is included and the end is not
    (`model_catalog.py:799-825`).
  - `price_error` (D): free text about a doubt.
  - `as_of`, `output_ceiling`, `context_window`, `reasoning`, `vision`, `capabilities`,
    `retired_alias_of`, `successor`, `metered_id`, `billing_exempt_reason`, `present_fields`,
    `provenance` (I, from the names; `provenance` is one of authored, sourced, learned, breadth,
    lane_config).
  - Other sections of the JSON: `pricing_conversion` (the default fractions used to derive a
    missing batch or cache-read rate), `cache_modifiers` (one provider's cache write multipliers
    for a 5-minute and a 1-hour lifetime, and its read fraction), `vendors`, `advisor_defaults`.
- **Counts.** 75 models from 11 providers. 72 have a single `price`. 1 of those 72 also has
  `price_intervals` (two intervals). 3 have no price. 6 carry a `price_error` text. Among the 72
  prices: `cached_in` is present on 65,
  `batch_in` and `batch_out` on 63, `batch_cached_in` on 19. There is no `unit_prices` section.
- **Written by.** Maintainers who edit the JSON; `author_catalog_records` (`model_catalog.py:1428`,
  I).
- **Read by.** `_load_records` (`model_catalog.py:552-561`), `as_price_table` (`:1073-1090`),
  `price_for_date_from_record` (`:799-825`), `pricing._derive_catalog_pricing_state`
  (`pricing.py:157-178`).
- **Does not cover.** A time of day. A second provider for the same model. Variants by service
  tier, context length or region. A rate for reasoning tokens. Prices by unit other than tokens
  (images, audio, search calls). Plan fees, limits or weights. Negotiated rates.
- **Defects.**
  - P1-a. One provider per model (`catalog_schema.sql:5`). Entering a price under a different
    provider is refused (`catalog_price_authoring.py:107-108`).
  - P1-b. Dates, not instants. A lookup date is reduced to a UTC calendar date
    (`model_catalog.py:778-796`). Rule 4 asks for the time of day.
  - P1-c. A single `price` is treated as starting on its `verified` date, or on the record's
    `as_of` (`model_catalog.py:813-815`). A call dated before the last check has no price row.
  - P1-d. 1 of 75 models has dated price rows.
  - P1-e. 3 models have no price.

### P2. Local catalogue layer and old overlay

- **Where.** `catalog_local.sqlite` in home (`model_catalog.py:183`, `:374-376`). An older overlay
  file `catalog_synced.json` in home (`:182`, `:282-284`).
- **Grain.** One record per model id per layer.
- **Written by.** `set_catalog_model_price` (`catalog_price_authoring.py:65-124`), reached from
  `pricing.set_price` (`pricing.py:102-108`) and from `refresh.py` with its write option
  (`refresh.py:91-105`); `merge_synced_catalog_layer` (`catalog_price_authoring.py:167-199`).
- **Read by.** `_merged_records` (`model_catalog.py:487-514`) with the field-by-field rule in
  `_merge_catalog_overlay_fact` (`:458-484`).
- **Does not cover.** A mark that separates a negotiated rate from a list price. Any way for
  another machine to learn of the entry.
- **Defects.**
  - P2-a. A machine can replace a shipped list price. Two machines can then price the same call
    differently (rule 10).
  - P2-b. Checking an unchanged rate again moves the start of the open interval forward
    (`catalog_price_authoring.py:60` together with `:114`). The earlier days lose their price row.
  - P2-c. A local entry that set only some rate fields hid the shipped values of the others. A fix
    is in progress on its own branch (pull request 0 in the build flow).

### P3. Copy of the LiteLLM price list

- **Where.** `litellm_prices.json` in home (`sync.py:13`, `pricing.py:111`).
- **Grain.** One entry per model id, with `_fetched`, `_source`, `providers`, `unit_models`,
  `context`, `capabilities` (`sync.py:174-192`).
- **Written by.** `sync.sync` (`sync.py:174-192`); `refresh_if_stale` (`:208-241`) under setting
  `pricing.refresh_days` (default 1 day, `config_schema.py:251-257`).
- **Read by.** `_load_pricing_breadth_snapshot` (`pricing.py:114-126`). The price table starts from
  this copy, so the copy supplies the price of any model the catalogue lacks (`pricing.py:163`). For
  a catalogue model, rate fields that the catalogue row does not set are taken from the copy's row
  for the same provider and model, when there is one (`pricing.py:168`). `_load_units`
  (`pricing.py:218-239`), which is the only source of unit prices.
- **Does not cover.** Dates on which a price took effect. Entries with a zero rate are dropped
  (`sync.py:112-118`).
- **Defects.**
  - P3-a. The copy is used as a price, not only as a check, for every model the catalogue lacks
    (rules 1 and 10).
  - P3-b. The check against the catalogue flags an absolute difference above 0.01 US dollars per
    million tokens, not a difference above 10% (`sync.py:164`). It reads only records with a
    single `price` (`:155`). It prints a message and stores nothing.
  - P3-c. Cached and batch rates derived by a fraction are not marked as derived
    (`sync.py:123-128`, `pricing.py:132-154`).

### P4. Price table in memory and the price functions

- **Where.** Module state built at import: `PRICING, PROVIDERS, AMBIGUOUS_BARE` (`pricing.py:186`).
  A per-process list of models seen without a price: `UNPRICED_SEEN` (`pricing.py:605`).
- **Functions.** `price` (`pricing.py:497-558`), `_cost` (`:561-562`), `price_card_token_cost`
  (`:568-596`), `cost_or_unpriced` (`:612-622`), `batch_cost` (`:625-630`),
  `input_cost_lower_bound` (`:633-653`), `realtime_cost` (`:656-662`), `estimate` (`:668-670`),
  `unit_price` (`:344-358`). Four lane variants in `lane_stamp_pricing.py`.
  `strict_request_billed_bound` (`request_billed_bound.py:92`).
- **Call sites, by search.** `realtime_cost(`: 77 lines in 39 source files. `pricing.price(`: 34
  lines in 27 files. `batch_cost(`: 21 lines in 10 files. `cost_or_unpriced(`: 13 lines in 11 files.
  Of these 145 lines, 8 are definition lines (3, 0, 3 and 2). The rest are calls, or text that
  names a call.
- **Does not cover.** The kind of usage, the plan, the account, the service tier, the context
  length or the region. A label on the result. A low and a high end.
- **Defects.**
  - P4-a. No date. `_cost` calls `price(model, provider)` without one (`pricing.py:561-562`).
    `realtime_cost` and `batch_cost` take no date (`:625-630`, `:656-662`). Rules 8 and 9.
  - P4-b. With a date that no interval covers, `price` raises (`pricing.py:523-525`). The target
    uses the nearest later price as a labelled historical proxy; it is a floor only with separate
    dated lower-bound evidence. A later $5 price alone cannot prove a $5 floor for earlier usage.
  - P4-c. An unknown price raises `PriceUnknownError` (`pricing.py:442-443`) or becomes 0.0
    (`cost_or_unpriced`, `:612-622`). Rules 6 and 7.
  - P4-d. A missing cache-read rate is replaced by the full input rate (`pricing.py:587-589`). A
    missing batch cache-read rate is replaced by the full batch input rate (`:582-584`). Neither
    is marked.
  - P4-e. Cache writes are priced at the input rate times the 5-minute multiplier, for every
    provider and every cache lifetime (`pricing.py:595`).
  - P4-f. There is no rate for reasoning tokens. Every function returns a bare number.
  - P4-g. `verify_pricing` checks two literal rates for one model (`pricing.py:673-682`).
  - P4-h. Freshness is a date and a number of days fixed in the module (`pricing.py:74-75`).

### P5. Rates stamped on rows

- **Where.** Columns `rate_in`, `rate_out`, `cache_read_rate`, `cache_write_rate` on `calls`
  (`calls.py:495-515`) and on `spend_events` (`ledger.py:130-262`).
- **Written by.** `_stamp_call_price_rates` (`calls.py:37-54`): only for kinds realtime and batch
  (`:39-40`), by day (`:43`), silently skipped when the price is unknown (`:44-45`), and with a
  cache-write rate for one provider only (`:50-51`). `_stamp_spend_event_catalog_rates`
  (`ledger.py:492-508`): from today's price, not the price on the row's date.
- **Does not cover.** Which price row was used. A label.

### P6. Price checks against other sources

- **Where.** Nothing is stored. Results are printed.
- **What exists.**
  - The LiteLLM check in P3-b.
  - `cross_check_openrouter` (`price_identity_judge.py:97-152`). It fetches another public
    catalogue. It matches model ids exactly, or by a model judgement that is kept in `model_facts`
    (`:18-40`). It compares input and output rates for equality (`:135`). For each difference it
    asks a model whether the rate needs a re-check, with the instruction to judge "not on a fixed
    percentage" (`:155-162`).
  - `refresh_verified_catalog_prices` (`refresh.py:124-150`). One paid model call with web search
    asks for two providers' official prices (`:32-43`). With its write option the result goes to
    the local layer (`:91-105`).
- **Defects.**
  - P6-a. No check raises an alarm at a 10% difference (rule 1).
  - P6-b. The only capture from a provider's own page is run by hand, on one machine, for two
    providers.
  - P6-c. A difference is not recorded, so it cannot "stay open until explained" (rule 11).

### P7. Model facts and image token rules

- **Where.** Table `model_facts` in the insights database (`models.py:67-69`): `model`, `key`,
  `value`, `confidence`, `source`, `verified`, `ts`; key is (`model`, `key`). The packaged file
  `image_token_rules.json` holds 79 rules that turn an image into a token count (B3).
- **Does not cover.** Prices. An image is priced as tokens at the ordinary input rate (B3).
- **Defects.**
  - P7-a. A model with no rule cannot have its image tokens counted: `image_tokens` raises
    (`analyze/cost_estimation/content_tokens.py:214-218`). On a realtime call the gate turns that
    into a refusal whether or not a cap exists, unless a force switch is set
    (`manage/admission/gate.py:1824-1826`, `:1790-1798`). By B3, 28 of the 56 image-capable models
    in the packaged catalogue have no rule. That count was not made again here.

## 4. Plan fees and limits

### F1. Plan fee settings

- **Where.** `config.json` in home (`config_store.py:41`), read with `_cfg_get`
  (`config_store.py:396-397`).
- **Declared keys.**
  - `subscription.plan_usd` (D): the total monthly fee, also from an environment variable
    (`config_schema.py:221-225`).
  - `subscription.plans` (D): a list of name and amount (`config_schema.py:226-229`).
  - `subscription.pace` (D): per lane, a policy and a share to hold back
    (`config_schema.py:230-241`).
  - `subscription.pace_reserve_frac` (D) (`config_schema.py:242-248`).
- **Keys that code reads but the settings list does not declare.**
  - `subscription.lane_plans`: fee per lane (`lane_balance.py:250`).
  - `subscription.lane_prompt_budget`: prompts and window days per lane (`lane_economics.py:368`,
    `:375`).
  - `subscription.anthropic_invoice_csv`: path of an invoice file (`claudecode.py:857`).
- **Built-in default.** When nothing is set, the code uses two named plans with literal monthly
  amounts and flags the total as assumed (`receipt_tally.py:901-914`).
- **Written by.** The user.
- **Read by.** `_plan_usd` (`receipt_tally.py:904-914`), `_plan_label` (`:917-928`), `_lane_fee`
  (`lane_balance.py:246-256`), `_plan_total_fee` (`lane_economics.py:322-330`).
- **Does not cover.** Which provider's plan and which tier. The billing day. Whether the plan is
  paid by the month or for a longer term. The account. Start and end dates. Earlier fees. Limits.
  Weights.
- **Defects.**
  - F1-a. With no fee per lane, the total is split evenly (`lane_balance.py:256`). Two callers
    divide by different counts: lanes that have a reading (`lane_economics.py:199`) and all
    registered lanes (`lane_balance.py:285`).
  - F1-b. The assumed default enters the month's real total, with a flag (`receipt_tally.py:785`,
    `:822-823`).
  - F1-c. Three keys are read but not declared (above).
  - F1-d. A fee has no date. Changing it changes every figure derived from it, past months
    included.
  - F1-e. A fee is scaled to a window by days ÷ 30, with 30 as a literal (`lane_economics.py:224`).

### F2. Lane registry

- **Where.** `store/reference_data/lane_registry.py:36-83`. Six rows.
- **Keys** (D, `:8-23`): `lane`, `provider`, `exec`, `kind`, `agentic`, `creds`, `keychain`,
  `probe_tier`, `reasoning`, `login`, `relogin_cmd`. One lane per provider is asserted (`:116`).
- **Does not cover.** A plan, a tier, a fee, a limit or an account.

### F3. Plan limits

- **Where.** There is no store of plan limits.
- **What stands in for one.**
  - The bucket labels that readers return (R1).
  - `_PERIOD_KEYWORDS` and `_bucket_period_days` (`lane_economics.py:50-51`, `:172-182`), which
    turn a bucket label into a window length by matching words in the label.
  - The prompt budgets in the undeclared setting (F1).
  - Thresholds: `routing.max_plan_fraction` (`config_schema.py:485-487`),
    `plan_admission.remaining_pct` (`:500-503`), `agent_spawn_gate.near_cap_remaining_pct`
    (`:491-495`).
- **Defects.**
  - F3-a. The length of a window is decided by words found in a label. That is a decision about
    meaning made by word match.
  - F3-b. No published allowance, no scope by model, no record of whether a window is fixed,
    rolling or starts at first use.

### What each provider publishes about how plan usage is counted (read 2026-12-23)

All pages below were read on 2026-12-23; where a page carries its own date it is kept with the
fact. "Not published" means the provider's own pages did not say. Quotes are kept under 15 words.
Secondary (third-party) evidence is labelled as such and kept apart from provider facts.

**Anthropic (Claude Pro / Max / Ultra).**

- **Unit of the limit.** Not published: no token, message or credit unit. "How fast you reach a
  limit depends on the model you use" (claude.com/pricing, read 2026-12-23); usage is called a
  "conversation budget" (support.claude.com/en/articles/11647753, read 2026-12-23).
- **Windows and resets.** A 5-hour window that "starts when you send your first message" and
  "resets in full five hours later"; and a weekly limit: "Weekly limits reset at a fixed time each
  week that is assigned to your account", with the next reset in Settings > Usage
  (support.claude.com/en/articles/11647753). A separate weekly limit for Fable
  (support.claude.com/en/articles/11049741, page date 2026-12-15). Weekly reset timezone: not
  published.
- **Model consumption rates.** Yes, qualitative only: "Opus costs several times more per turn than
  Sonnet, and Sonnet more than Haiku." (support.claude.com/en/articles/14552983, page date
  2026-12-10). No numeric multiplier is published. The weekly limit "applies across all models"
  (11049741).
- **Token types.** Effort level is a consumption factor ("the effort level you've selected",
  11647753) through the tokens produced; no separate effort surcharge is documented. Caching
  counts for less ("caching that helps you optimize your limits",
  support.claude.com/en/articles/9797557, page date 2026-12-09). No published weighting of input
  vs cached input vs output vs thinking tokens.
- **Not counted.** Claude Duet background work "counts toward your weekly limit but not your
  five-hour limit" (11647753). Nothing else is explicitly excluded.
- **Allotments.** Relative only: Max has "five times the Pro plan's usage every five hours and
  every week" (11049741). Pricing table: Pro 1x, Max 5x per 5 hours and per week; Ultra 10x weekly
  with "No 5-hour limit‡" for verified accounts; Fable "50% of weekly limits"; Max includes
  "$100/month" API credits, Ultra $200 (claude.com/pricing, read 2026-12-23).
  The target treats included-credit use as covered by that one subscription fee, with no second
  incurred charge: a $100 fee and $100 face of included-credit use remain $100 incurred, not
  $200. Purchased credits instead incur their allocated paid basis on use (target model §6.7).
- **At the limit.** Block until reset, upgrade, or paid overage; "usage credits are billed at
  standard API rates" (support.claude.com/en/articles/12429409, read 2026-12-23). Claude Code "may
  keep working briefly so it can finish the step in progress"
  (support.claude.com/en/articles/11145838, read 2026-12-23); on Max at each 5-hour limit, on Pro
  once per week.
- **Reading the allowance.** `/usage` in Claude Code shows plan usage limits with "a breakdown of
  what counts against your plan limits", as progress bars/percent plus reset times, no token unit
  (code.claude.com/docs/en/commands, read 2026-12-23). Settings > Usage on claude.ai shows use and
  time remaining (11647753). No public API endpoint, response header or documented local file.
- **Price.** "The Max plan is available for $100 per month." (11049741, page date 2026-12-15);
  billing cycle monthly only (claude.com/pricing, read 2026-12-23).
- **Secondary evidence (third-party, unverified).** Anthropic's July 2025 emails estimated ~225
  messages per 5 hours on Max 5x (TechCrunch/Yahoo, 2025-07-28), later withdrawn; historical only.
  A reported bug: Agent SDK usage drains the 5-hour limit faster than Claude Code (daily.dev,
  2026-10-25). A class action alleges Max 20x delivered six to eight times Pro (Kahn v. Anthropic,
  filed 2026-06-14; allegation, not provider-published).

**OpenAI (ChatGPT / Codex).**

- **Unit of the limit.** Tokens, surfaced only as a percentage: "your usage for ChatGPT and Codex
  will be measured in tokens"; "The percentage left doesn't translate to a fixed number of images,
  reports, messages, or minutes" (help.openai.com/en/articles/20001625, updated ~2026-12-18).
- **Windows and resets.** Pro tiers weekly only ("Pro 100, Pro 200, and Pro 500 | Weekly only");
  Plus and Business Standard have a 5-hour and a weekly window; "A 5-hour reset doesn't refill
  your weekly allowance." (help.openai.com/en/articles/12642688, updated 2026-12-23). Reset times
  are account-specific, shown in Settings → Usage; rolling-vs-fixed and timezone not stated.
- **Model consumption rates.** Yes, published per-model credit rates per 1M tokens
  (input/cached/output): GPT-6.2 Sol 50/2.5/250 vs GPT-6 Astra 250/25/1,250
  (developers.openai.com/codex/pricing, read 2026-12-23). "Ultrafast uses your included allowance
  at 8× the Standard rate and purchased credits at 6×" (help.openai.com/en/articles/9793128,
  ~2026-12-21). Images use "3–5 times as much of your allowance as a similar turn without an
  image" (Codex pricing page).
- **Token types.** Input, cached input and output are priced separately ("Input is what the model
  reads."; "Cached input is the part it can reuse."). Reasoning effort changes token volume only:
  "Higher reasoning can use more tokens."; "The price per token stays the same for a given model
  and speed." No separate reasoning-token billing class is published.
- **Not counted.** Instant text chats ("don't count toward your allowance"); cache writes ("Codex
  doesn't charge for cache writes."); auto-review safety checks ("are free and don't count toward
  your plan's usage limits", help.openai.com/en/articles/11369540, ~2026-12-22). Counted: failed
  tasks ("even if ChatGPT or Codex makes a mistake") and tool use ("Tool use, retrieval, and
  caching also affect the total.").
- **Allotments.** Pro tiers have none — only "More than Pro 100" / "Highest of the three tiers"
  (9793128). Plus/Business 5-hour message estimates per model are published (GPT-6.2 Sol 17–180,
  GPT-6 Luna 350–3,000) with the caveat "These estimates are not fixed message limits"
  (developers.openai.com/codex/pricing). Weekly quotas for any tier: not published. A typical
  GPT-6.2 Sol Codex task "can use 2–15 credits" (12642688).
- **At the limit.** The turn may continue "subject to fair-use limits" (11369540); then wait,
  upgrade, or "buy personal credits" (20001625). Overage is purchased credits at the per-1M-token
  credit rates; the USD price per credit is not fixed on-page. "Switching to Instant won't restart
  a Codex task."
- **Reading the allowance.** No API or header for personal plans. Official surfaces: Codex CLI
  `/status` and Settings → Usage. Enterprise only: Compliance API / Codex Enterprise Analytics API
  (11369540).
- **Price.** Tiers Pro 100 / 200 / 500 at $100 / $200 / $500 per month, monthly only (9793128);
  "Paid plans … are priced per user per month." (openai.com/chatgpt/pricing, read 2026-12-23).
- **Secondary evidence.** Session-log tools report a 300-minute and a 10,080-minute window, with
  Pro showing only the weekly window (caprock.dev, 2026-12-19); windows are reported as rolling,
  with a rate_limits snapshot in session files (usagebar.com, 2026-12-20). Pro per-window message
  estimates are relayed without an official source (jdhodges.com, 2026-09-05). Pre-2026-12 figures
  predate the ChatGPT+Codex allowance merge and are likely stale.

**Google (Gemini / Antigravity).**

- **Unit of the limit.** Compute, no token or message unit: "Gemini Apps have compute-based usage
  limits" (support.google.com/gemini/answer/16275805, read 2026-12-23); "rate limits correlate
  with the amount of work done by the agent" (antigravity.google/docs/plans/, read 2026-12-23).
  The legacy Gemini CLI counts requests: "1000 model requests / user / day" and "60 model
  requests / user / minute" (Gemini CLI repo quota doc, read 2026-12-23); "one prompt might result
  in multiple model requests" (cloud.google.com/gemini/docs/quotas, updated 2026-12-23).
- **Windows and resets.** "Your limit refreshes every 5 hours until you reach your weekly limit."
  (help page). Antigravity: Pro "refreshed every five hours until the weekly limit is reached";
  Ultra "refreshed every five hours" plus "highest weekly rate limits"; Free/Plus "refreshed
  weekly" (antigravity.google/docs/plans/). "The models in a group share a weekly limit and a
  five-hour limit." (antigravity.google/docs/cli/commands/usage/, read 2026-12-23).
  Rolling-vs-fixed and timezone not stated.
- **Model consumption rates.** Plan multipliers: Plus "Two times (non-AI plans)", Pro "Four
  times", Ultra "5x (Pro plan)" and "20x (Pro plan)" (one.google.com/about/google-ai-plans/, read
  2026-12-23); "AI Ultra: 5x or 20x higher than AI Pro limits depending on your subscription"
  (help page). No per-model numeric multiplier; Antigravity groups quota per model group.
- **Token types.** Nothing published on input/cached/output/thinking accounting for plan quota.
  Overage only: "AI credits are deducted based on standard API pricing" (help page); "AI credits
  are consumed at standard Gemini Enterprise consumption pricing" (plans page). Thinking levels
  Low/Medium/High/Extra exist (antigravity.google/docs/models/, read 2026-12-23); no numeric quota
  effect is published.
- **Not counted.** Only "Unlimited Tab completions" on all plans (plans page). Cache reads, failed
  requests and tool calls are not addressed.
- **Allotments.** Legacy/free numbers: 1,000 requests/day plus 60/minute on a free Google login;
  "250 model requests / user / day" and 10/minute on an unpaid API key (Gemini CLI repo doc). Code
  Assist Standard 1,500 requests/day, Enterprise 2,000/day (cloud.google.com/gemini/docs/quotas,
  updated 2026-12-23). Antigravity numeric allotments: not published — quota is "primarily
  determined by available capacity" (plans page).
- **At the limit.** Gemini Apps: continue with Flash-Lite, or upgrade, wait, or purchase AI
  credits on Pro/Ultra (help page). Antigravity: an overage toggle — on, it spends credits and
  switches back at refresh; off, it waits (plans page). Cloud quotas: once the daily maximum is
  reached, "no further requests can be made" (cloud quotas page).
- **Reading the allowance.** `agy usage` (v1.5.22+) prints one row per quota limit — "a percentage
  or a count, and when it resets" — with `agy usage --json` for scripts, plus in-session `/usage`
  (alias `/quota`) (antigravity.google/docs/cli/commands/usage/, read 2026-12-23). Gemini Apps
  Settings > Usage Limits; legacy CLI `/stats`.
- **Price.** Google AI Pro $19.99/month or $199.99/year; Ultra 5x $99.99/month; Ultra 20x
  $199.99/month; "Ultra plans are billed monthly only" (one.google.com, read 2026-12-23).
- **Secondary evidence.** Consumer access to the legacy Gemini CLI reportedly ended 2026-06-18
  (The New Stack, 2026-05-26). Third parties claim Pro 1,500 and Ultra 2,000 requests/day for
  Gemini CLI (aftergradient.com, 2026-10); the current repo page shows numbers only for Code
  Assist. A forum thread reports multi-day lockouts on Pro despite the 5-hour refresh (Google AI
  Developers Forum, 2026-03-06).

**Moonshot AI (Kimi).**

- **Unit of the limit.** A shared monthly credit pool "metered by token usage", displayed as a
  percentage (kimi.ai/help/membership/membership-overview, read 2026-12-23; page prices captured
  2026-10-19).
- **Windows and resets.** "Only the rolling 5-hour rate window applies" plus the monthly pool;
  "The weekly quota limit is removed for both legacy and new plans"
  (kimi.com/code/docs/en/kimi-code/membership.html, read 2026-12-23). "Credits reset at the start
  of each billing cycle" and "refresh credits monthly, with no rollover" (help overview). "Your
  quota will reset when the current 5-hour window ends."
  (kimi.com/code/docs/en/kimi-code/error-reference.html, read 2026-12-23). No timezone published
  for either reset.
- **Model consumption rates.** Published: K3.1 Pro Highspeed "about twice the quota usage of the
  regular version"; K2.7 Code Highspeed "3× quota usage"; "k3 (1M) consumes about twice as much
  quota as k3-256k" (kimi.com/code/docs/en/kimi-code/models.html, read 2026-12-23). K3.2 Flash
  offers "several times the token quota of models such as K2.8 and K3.1 Pro" (docs membership
  page).
- **Token types.** Published only for the paid Extra Usage wallet: "Billing depends on the
  request's input/output volume and cache hit rate" (docs membership page). No per-effort
  multiplier; "Changing thinking effort also invalidates the context cache" (docs models page);
  K3.1 Pro and K3.2 Flash require thinking.
- **Not counted.** Not published.
- **Allotments.** Relative only: Plus 1×, Pro 2×, Max 5×, Ultra 10× — "Ultra provides 10× Agent
  credits, twice the 5× offered by Max" (help overview). Labelled Agent credits; whether they
  apply 1:1 to Kimi Code quota is not published. Absolute quota sizes for any window or tier: not
  published.
- **At the limit.** HTTP 429 block: "You've reached your 5-hour usage limit"; monthly exhaustion
  puts the account in "a frozen state" (error-reference). "Tasks already in progress can be
  completed normally." (kimi.ai/help/membership/membership-pricing, read 2026-12-23). Overage: the
  prepaid Extra Usage wallet — "Extra Usage pricing is close to the official API pricing",
  "minimum ¥25 per top-up", balance never expires, optional monthly spending cap (docs membership
  page).
- **Reading the allowance.** CLI `/usage` ("type /usage on the command line to check directly",
  docs membership page); the Kimi Code Console shows remaining quota and reset time; web/app
  Settings → Subscription shows balance percent, next refresh and the last 1,000 usage records.
  Freshness: "Usage details may have a brief delay." No published API endpoint, header or file.
- **Price.** Ultra $199/month or $1,908/year ($159/month equivalent); Plus $19, Pro $39, Max $99
  monthly (kimi.ai/help/membership/membership-pricing, read 2026-12-23). Personal memberships: all
  devices and up to 5 API keys share one quota; a separate Enterprise plan exists.
- **Secondary evidence.** DigIntoAI (2026-10-22) says legacy plans keep a weekly window; the
  current official docs say it is removed. A third-party extrapolation puts Ultra at about 3.8
  billion tokens a month on K3 (BenchLeader/Real API Pricing, 2026-09-08; not provider data).

**Z.ai (GLM Coding Plan).**

- **Unit of the limit.** Credits. Credit usage = (input tokens × input multiplier + cached input
  tokens × cached multiplier + output tokens × output multiplier) ÷ 10,000
  (docs.z.ai/devpack/overview, no page date, read 2026-12-23).
- **Windows and resets.** "5-hour credits: Dynamically refreshed; credit quota resets 5 hours
  after consumption" (rolling) and "Weekly credits: Activated upon subscription; resets every 7
  days" — a 7-day cycle from order time, not a calendar week (docs overview;
  docs.z.ai/devpack/faq: "quota is refreshed and reset on a 7-day cycle"). No reset timezone
  stated. "Peak hours: Monday to Friday, 14:00–18:00 Singapore Standard Time (UTC+8)"; "During
  off-peak hours, model usage is charged at 50% of the standard credit rate." (docs overview).
- **Model consumption rates.** Published table (docs overview): GLM-5.4 input 4.6 / cached 1.1 /
  output 16; GLM-5.3 6.9 / 1.7 / 24; GLM-5.3-Flash 1.15 / 0.28 / 4. Tools: MCP credit usage =
  number of calls × the output multiplier; Web Search, Web Reader and Zread 1.2 per call.
- **Token types.** Input, cached input and output are priced separately; cached input is about
  4–6× cheaper than fresh input. Reasoning/thinking tokens and any effort surcharge: not
  published.
- **Not counted.** Nothing is listed as free; cached input is counted but discounted, and MCP
  vision understanding is counted inside GLM-5.3-Flash usage (docs table note).
- **Allotments.** Published: Lite 2,000 / 10,000; Pro 12,000 / 60,000; Max 28,000 / 140,000
  credits (5-hour / weekly) (docs overview). Derived estimate, not provider-published: at 95–98%
  cache hit the Max weekly allotment is about 1,014–2,195M tokens on GLM-5.4, 676–1,463M on
  GLM-5.3, 4,094–8,866M on Flash.
- **At the limit.** Hard block until the next 5-hour refresh; "The system will not deduct from
  your account balance." (FAQ). No auto-overage. A paid "Credits Pack" exists for extra usage; its
  price is not stated (docs overview).
- **Reading the allowance.** In-console only: "You can view the progress of your quota consumption
  in the subscription" (FAQ); a Charge Type page shows tokens consumed under each pricing type
  (docs). No documented API endpoint, header or file.
- **Price.** "Starting at just 18 USD per month" — only Lite's price is published (docs overview).
  Official Pro and Max USD prices: not published. Per subscriber: "Account sharing or multi-user
  access is prohibited" (docs.z.ai/devpack/usage-policy).
- **Secondary evidence.** Trackers report Lite $18 / Pro $80 / Max $168 monthly (costgoat.com,
  2026-12-02; aipricing.guru, 2026-11-29). Community tools call GET
  api.z.ai/api/monitor/usage/quota/limit for 5-hour/weekly percentages and reset times, described
  as official monitor endpoints but not found in Z.ai's own docs. An unresolved feedback issue
  alleges Flash billed about 10× the documented cached multiplier (github.com/zai-org/feedback
  #1428, 2026-11-07).

**xAI (Grok / X Subscription).**

- **Unit of the limit.** A percentage of a compute pool: "The usage pool is shown as a percentage
  used and will be broken down by product."; "Different products cost different amounts depending
  on how much compute that product requires." (grok.com/faq, read 2026-12-23).
- **Windows and resets.** Weekly: the pool "resets every week on a schedule shown in the Usage
  tab" (grok.com/faq); the date and time are per account. Free Chat/Voice usage "are separate from
  your weekly usage limit and resets on their own schedule" (schedule unpublished).
  Rolling-vs-fixed and timezone not stated.
- **Model consumption rates.** Product-level only: "Usage rates vary by product, so different
  activities can draw different amounts." (docs.x.ai usage-limits, page dated 2026-10-11). "A chat
  message uses little compute"; "a long coding task uses far more" (grok.com/faq). Voice draws
  from the weekly pool by audio time, "including quiet stretches". No per-model multiplier is
  published. 720p video falls back to 480p at the tier cap (grok.com/faq).
- **Token types.** Nothing published for the subscription pool.
- **Not counted.** Third-party models "are not included in the weekly usage pool" (docs.x.ai
  usage-limits); "Third-party models in Grok Build are billed separately." (x.ai/pricing, read
  2026-12-23). Cache reads, tool calls, failed requests: no statement.
- **Allotments.** None. Only tier relatives: Premium 4x, Super 15x, Ultra 50x vs Plus
  (x.ai/pricing); Free is "Limited".
- **At the limit.** "paid features will pause until your weekly limit resets"; free Chat/Voice
  remain — "not a hard stop" (grok.com/faq). Overage: Extra Usage Credits from $5, web-only,
  expiring one year after purchase, "priced at standard rates"; optional Auto Top Up with a
  user-set monthly cap (grok.com/faq).
- **Reading the allowance.** Settings → Usage shows a progress-bar percentage, a per-product
  breakdown, "your weekly reset date and time," and the credits balance (grok.com/faq). No
  documented API, CLI command or header; freshness not stated.
- **Price.** Premium $30/month; also Plus $8, Super $100, Ultra $200 (x.ai/pricing, read
  2026-12-23). "each paid seat has its own weekly pool" (docs.x.ai usage-limits).
- **Secondary evidence.** Undocumented endpoints are reported to return tier, percent used and
  reset time (github.com/toml01/grok-usage, read 2026-12-23). Third-party quota tools see only
  "percent + reset" for xAI (github.com/Willxup/cpa-usage-keeper#329). Whether subscription-OAuth
  API traffic shares the pool is unsettled (Warp docs say it does; secondary blogs say API is
  billed separately).

### What this means for plan weights

- **Published consumption rates that can serve as starting weights.**
  - Z.ai: exact per-token-type multipliers per model — GLM-5.4: input 4.6, cached 1.1, output 16;
    GLM-5.3: 6.9, 1.7, 24; GLM-5.3-Flash: 1.15, 0.28, 4 — plus off-peak at 50%, MCP calls at the
    output multiplier, and Web Search / Web Reader / Zread at 1.2 per call
    (docs.z.ai/devpack/overview).
  - OpenAI: credit rates per 1M tokens per model — GPT-6.2 Sol 50/2.5/250, GPT-6 Astra
    250/25/1,250 (input/cached/output) — Ultrafast at 8× Standard, images at 3–5× a comparable
    text turn (developers.openai.com/codex/pricing; help.openai.com/en/articles/9793128).
  - Moonshot: relative model multipliers only — K3.1 Pro Highspeed 2×, K2.7 Code Highspeed 3×, k3
    (1M) about 2× k3-256k (kimi.com/code/docs/en/kimi-code/models.html).
- **No published numeric consumption rates** — Anthropic supplies qualitative ordering, Google
  tier multipliers but no per-model/token rates, and xAI product-level variation. Those dated,
  sourced facts can initialize only labelled estimates. A numeric fit requires aligned provider
  readings and complete observed usage; no reading leaves the estimate labelled.
- **Readings a program can read.**
  - Google: `agy usage --json` — percentage or count plus reset time
    (antigravity.google/docs/cli/commands/usage/).
  - Moonshot: CLI `/usage`, Console remaining quota and reset time, web balance percent (docs
    membership page).
  - OpenAI: Codex CLI `/status` and Settings → Usage on personal plans; Enterprise Analytics API
    for Enterprise only.
  - Anthropic: `/usage` in Claude Code — percent plus reset times, no token unit
    (code.claude.com/docs/en/commands).
  - xAI: Settings → Usage percent only; no documented programmatic read.
  - Z.ai: console only; the reported monitor API endpoint is third-party, not in Z.ai docs.

The target interpretation is in [target model sections 3, 6.9 and 8](target-data-model.md):
provider counting facts initialize **consumption** weights, not fee allocation. Fit model and
token-kind consumption rates to movement between readings over the same span; record reasoning
level on each row and give it a separate consumption dimension only if it explains additional
error. Scope consumption to account, limit and independent pool: 10 units may count 10 against
a weekly limit and 0 against a five-hour limit. A published not-counted token kind is evidence to test against readings, not an assumed
zero. Fee-allocation weights separately spread a positive plan fee. Weekly predicted versus
observed fractions are reported per plan and gated; capacity uses consumption weights only.

## 5. Usage readings

### R1. Usage readers

- **Where.** Each plan lane's executor module offers `usage()` or a report reader
  (`lanes.py:658-659`).
- **Shape** (D, `lane_quota.py:4-6`): a list of buckets, each with `bucket` (a label),
  `remaining_pct` and `reset_ts`.
- **One reader read here.** It parses lines of the form "label: N% used" into a whole percent and
  an optional reset date (`subscription_exec.py:147-159`, `:120-144`). It is read at most every
  300 seconds (`:46`). The other five readers are described in B2: each returns a percent and a
  reset time.
- **Does not cover.** A count of tokens or credits. Which published limit a bucket is. Whether the
  percent is rounded or cut. Usage of the same plan by other tools.
- **Defect.** R1-a. The module header at `lane_quota.py:11-13` says two lanes have no reading. Two
  functions parse a reading for those same two lanes (`subscription_headroom_surfaces.py:55`,
  `:66`). The two do not agree. Whether the parsers are wired to the lane readers was not checked.

### R2. Latest reading per lane

- **Where.** State file `lane_headroom_state.json` in home (name at `lanes.py:519`; path rule at
  `config_store.py:1292-1295`).
- **Grain.** One snapshot. Each write replaces the last (`lanes.py:708`).
- **Keys** (I, from `lanes.py:692-697` and `:703`): `asof`; per lane `lane`, `provider`,
  `remaining_pct`, `reset_ts`, `buckets`, `known`, `reader_present`, `headroom_state` (one of
  `known`, `reader_no_data`, `no_reader`; `:520-522`), `headroom_gap`, `headroom_source`,
  `headroom_n`, `headroom_window`, `headroom_uncertainty`, `remaining_abs`.
- **Written by.** `lane_headroom` (`lanes.py:641-711`), refreshed when older than half an hour
  (`:526`, `:612-638`).
- **Read by.** Routing and admission, which read the snapshot and never call a provider tool
  (`plan_admission.py:113`).
- **Does not cover.** History.
- **Defect.** R2-a. The refresh interval is read from `lanes.headroom_refresh_hours`
  (`lanes.py:616`), which is not declared. The companion setting
  `lanes.headroom_max_usable_age_hours` is declared.

### R3. Reading samples for the allowance estimate

- **Where.** State file `lane_economics_samples_state.json` in home (`lane_economics.py:43`).
- **Grain.** Per lane and bucket, a list of at most 60 samples (`:44`).
- **Keys** (I, `:70-104`): `ts`, `remaining_pct`, `reset_ts`, `cum_tok`. `cum_tok` is the running
  total of input plus output tokens for that lane, summed from `calls` (`:58-67`).
- **Written by.** `record_samples` (`:70-104`). Errors are swallowed.
- **Read by.** `estimate_cap` (`:135-143`): the median of token change ÷ fraction change over pairs
  of samples that share a reset time and moved at least 1% (`:112-123`, `:45`). `economics`
  (`:185-249`) then computes fee × (window days ÷ 30) ÷ that allowance (`:222-225`).
- **Does not cover.** Cached tokens, differences between models, weights, time of day. Usage that
  spendguard did not see.
- **Defects.**
  - R3-a. Only 60 samples per bucket are kept, so a month cannot be recomputed later.
  - R3-b. Tokens are counted without weights: input plus output only.
  - R3-c. The estimate is a median. A window in which some usage was not seen pulls it down.
  - R3-d. The bucket that sets the price is the one with the fewest tokens left (`:233`), so the
    price of the same token changes with which bucket is tightest.
  - R3-e. The module's own text says every token under the allowance costs nothing at the margin
    (`:5-6`). Rule 4 says a plan token is never priced at zero.

### R4. Largest measured token cost per lane

- **Where.** State name `lane_token_cost_maxima` (`lane_quota_cost.py:18`). By search only.
  Contents and meaning: could not determine.

### R5. Overage signals

- **Where.** `overage_status_cache.json` beside the ledger database (`overage.py:37-38`). A
  rebuildable scan cache with tables `entries`, `overage_offsets`, `directories`
  (`claudecode.py:414-424`).
- **Keys** (D, `overage.py:81-84`): `ts`; `status` with `on_overage_now`,
  `observed_overage_windows`, `real_overage_by_month_usd`.
- **Written by.** `current_overage_status(force=True)` (`overage.py:102-155`). It is fresh for 60
  seconds by default (`:23`).
- **Source.** Lines in one provider tool's transcripts that say a limit was hit
  (`claudecode.py:588-589`), turned into windows (`:594-642`); and invoice months from the ledger.
- **Does not cover.** Other providers. Amounts: only windows.
- **Defects.**
  - R5-a. The weekly limit hit is found by a fixed phrase in transcript text (`claudecode.py:588`).
  - R5-b. The freshness setting `plan_admission.overage_status_ttl_s` is read (`overage.py:30`)
    but not declared.

### R6. Prepaid balances

- **Where.** `balances.json` in home (`balances.py:33`). By search and module header only.
- **What it is** (D, header `:1-21`): per vendor, the balance that can still be spent on metered
  calls, refreshed every 6 hours (`config_schema.py:268-272`). Which field of the vendor's answer
  is the spendable balance is decided by a model call.
- **Does not cover.** Plan allowances.
- **Defect.** R6-a. The header names settings `balances.pools` and `balances.endpoints`. Only
  `balances.refresh_hours` is declared.

## 6. Call rows

### C1. `calls`

- **Where.** The ledger database (`config.db_path()`; default file `spend.db` in home,
  `config_schema.py:972`). Table defined at `calls.py:440-449`, with added columns at `:495-515`.
- **Grain.** One row per recorded call outcome, success or failure (D, `calls.py:701-711`).
- **Columns.**
  - Identity (I): `id`, `ts` (UTC, to the second, `:787`), `chain`, `intent`, `caller`, `project`.
  - What ran (I): `provider`, `model`, `kind`, `executor` (the lane), `requested_model`,
    `served_model`, `resolved_lane`, `redirect_reason`, `effort`, `effort_sent`, `effort_applied`,
    `effort_basis`, `effort_reason`.
  - Usage (I): `in_tok`, `out_tok`, `cache_read_tok`, `cache_write_tok`, `reasoning_tokens`,
    `token_usage_complete`.
  - Money (I): `cost` (one number) and `cost_nano`; `input_cost_floor` and its nano copy;
    `settlement_complete`; the four rate columns (P5).
  - Outcome (I): `outcome`, `http_status`, `provider_error`, `retry_after`, `attempts`,
    `disposition`, `disposition_reason`, `retry_of`, `fell_from`, `fell_reason`, `finish`.
  - Other (I): prompt and output hashes and snippets, quality fields, request limits and
    snapshots, process facts.
- **Values of `kind` seen in code.** realtime, batch, subscription. The column is free text. The
  full set written over time: could not determine.
- **Written by.** `record_call` (`calls.py:701`; 21 call sites by search). The plan lane writer
  (`adapters.py:2135-2140`).
- **Read by.** Per-intent caps, which sum a money column of `calls` (`calls.py:985-1008`; the
  reader at `store/spend_search/ledger_read.py:388` was not read). Lane value
  (`lane_value.py:50-55`). The allowance estimate (`lane_economics.py:58-67`). Receipt lane
  activity (`receipt_tally.py:368-381`).
- **Does not cover.** The plan, the plan month, the account. Service tier, context length, region.
  Usage seen outside spendguard's own calls. A second money amount. Which price row was used.
- **Defects.**
  - C1-a. A plan call is recorded with cost 0.0 (`adapters.py:2135`), an input cost floor of 0.0
    (`calls.py:627-628`) and no rates (`calls.py:39-40`). Rule 4.
  - C1-b. Unknown tokens become 0. `record_call` defaults `in_tok=0, out_tok=0` (`calls.py:701`).
    The lane writer passes `s.get("in_tok", 0)` and passes no cache or reasoning tokens
    (`adapters.py:2135-2140`). Rule 5.
  - C1-c. `in_tok` does not mean one thing. One lane adds fresh input, cache-write input and
    cache-read input into it (`subscription_exec.py:257-258`). The transcript miner passes fresh
    input only, with cache tokens apart (`claudecode.py:276-290`).
  - C1-d. A lane sets a flag when its token counts are estimates
    (`subscription_exec.py:274-275`). The flag is not stored (B2).
  - C1-e. Nothing rejects a fourth value of `kind`.
  - C1-f. Per-intent caps sum `calls` money (`calls.py:985-1008`). An estimated plan cost written
    into `cost` would be counted as spend by those caps.

## 7. Money rows

### M1. `spend_events`

- **Where.** The ledger database. Table defined at `ledger.py:130-262`.
- **Grain.** One row per charge, fee, mined usage value, correction or marker.
- **Columns** (D where the source comments say so, else I).
  - Identity: `id`, `dedup_key`, `source`, `content_hash`, `schema_version`.
  - Time: `ts_utc`, `occurred_at`, `recorded_at`, `tz`, `local_datetime`, `day`, `period`,
    `eligibility_window`, `window_start`, `window_end`.
  - Money, as decimal text with a whole-number nano-dollar copy each: `batch_usd`, `realtime_usd`,
    `est_chat_usd`, `remote_compute_usd`, `subscription_usd`, `external_usd`; also `currency`,
    `base_usd`, `fx_rate`. The kind mapping directs one charge to one money column
    (`ledger.py:315-319`; `budget.py:458-467`), but the recording path does not enforce one
    amount per row: `record_event` collects every nonzero money column (`ledger.py:841`) and
    sets `cost_type` from it only when exactly one is nonzero, leaving `cost_type` empty when
    several are set (`ledger.py:853`). A row can therefore hold both `batch_usd` and
    `realtime_usd`. `est_chat_usd` is kept out of every real total (D, `ledger.py:291-298`).
  - Kind of number: `cost_type`, `billed`, `is_meta`, `cost_basis` (one of estimate, billed,
    assumed, reconstructed, unpriced; `budget.py:453`), `amount_confidence`, the four rate columns.
  - What ran: `provider`, `model`, `model_kind`, `finish`.
  - Usage: `in_tok`, `out_tok`, `cache_read_tok`, `cache_write_tok`, `reasoning_tok`, `num_calls`,
    `num_items`, `latency`.
  - Attribution and billing: `org`, `team`, `projects`, `project_primary`, `member_ref`, `key_fp`,
    `account_id`, `customer_id`, `cost_center`, `engagement`, `billable`, `invoice_id`.
  - Lineage: `conv_id`, `seg_id`, `call_id`, `batch_id`, `script`, `repo`, `host`, `intent`,
    `actor`, `chain`, and more.
  - Life cycle: `status` (draft, posted, reconciled, locked, reversed, void), `revision`, `locked`,
    `locked_at`, `lock_reason`, `reverses_id`, `adjusts_id`, `superseded_by`.
  - Reconciliation: `reconciled`, `reconciled_vs`, `reconciled_at`, `reconciliation_id`,
    `gap_flag`, `period_closed`, `recon_marker`.
- **Written by.** `record_event` (`ledger.py:817-898`) through `_record_spend_event`
  (`budget.py:47-90`) and the one kind mapping `charge_to_event` (`budget.py:470-513`).
  Corrections: `reverse` (`ledger.py:1032-1051`) and `adjust` (`:1054-1065`) add a linked row and
  leave the original. `update` (`:902-944`) changes an open row in place. `delete` (`:1777-1794`)
  removes rows. `lock_period` (`:964-974`) locks a month.
- **Who writes which rows.** The gate writes metered charges (B3). The transcript miner writes
  each mined turn as `est_chat` at the API price (`claudecode.py:276-293`). The overage step
  writes realtime rows (`claudecode.py:694-700`). The invoice import writes fee and overage rows
  (`claudecode.py:906-912`). True-down writes negative correction rows (`ledger_sync.py:217-237`).
- **Read by.** The receipt (`receipt_tally.py:751-755`), `est_value_dec` (`ledger.py:1347-1352`),
  `subscription_dec` (`:1354-1358`), `sum_dec` (`:1796`), the rollups (K2).
- **Does not cover.** An estimated amount beside the real amount on the same row. A label of
  exact, estimated or floor. A low and a high end. Which price row was used. The plan month. A
  fee row for each plan month. The used and unused parts of a fee.
- **Defects.**
  - M1-a. One amount per row is the intent of the kind mapping, but nothing enforces it: a row
    can carry several nonzero money columns, and then `cost_type` is empty (`ledger.py:841`,
    `:853`). Rule 2 asks for real and estimated dollars on every row.
  - M1-b. `est_chat_usd` holds what plan usage would have cost at API prices
    (`ledger.py:1347-1352`, `claudecode.py:278`). This is the separately labelled API-price
    value, not guarded savings. The estimated cost of a plan call is tokens times the positive
    plan lane price, and it has no column today.
  - M1-c. Token columns default to 0 (`ledger.py:178-182`). `_record_spend_event` defaults
    `in_tok=0, out_tok=0` (`budget.py:48`). Rule 5.
  - M1-d. A row that could not be priced has no money column at all (`budget.py:507-509`,
    `ledger.py:842-849`). Rule 6 asks for a price on every row, with a label.
  - M1-e. A mined turn that cannot be priced is skipped (`claudecode.py:277-283`), and the file's
    progress mark still moves past it (`:296-297`). Rule 7 asks that such usage is still recorded.
  - M1-f. Turns inside an observed limit-hit window are booked again as realtime, billed, at their
    full API-price value (`claudecode.py:645-700`). Rule 5 says projected overage is an estimate
    until a bill proves it.
  - M1-g. A plan fee row exists only after an invoice file is imported. The fee is recognised by
    matching one literal amount; every other charge from that source becomes overage
    (`claudecode.py:885-890`).
  - M1-h. `delete` removes the row and its audit line carries no old value
    (`ledger.py:1789-1791`). It is used by the overage step (`claudecode.py:690`), by the invoice
    import (`claudecode.py:903`) and, by its own description, by true-down
    (`ledger_sync.py:229-230`). Rule 12 asks for a correction that keeps the original.
  - M1-i. `update` keeps the old value only in `spend_audit`. `reprice_unpriced` uses it for open
    rows (`budget_unpriced.py:20-30`).
  - M1-j. Rates are stamped from today's price (P5).
  - M1-k. `amount_confidence` has no writer (`ledger.py:165`; B3).

### M2. `spend_audit` and `ledger_locks`

- **Where.** `ledger.py:264-278` and `:280-287`.
- **Columns.** `spend_audit` (D): `id`, `event_id`, `ts`, `actor`, `pass`, `field`, `old_value`,
  `new_value`, `reason`, `prev_hash`, `row_hash`. Rows are only added and each carries the hash of
  the one before. `ledger_locks` (D): `period` (year and month), `locked_at`, `reason`, `actor`.
  Every month up to the latest locked one is locked.
- **Read by.** `verify_audit_chain` (`ledger.py:1825-1852`).
- **Does not cover.** A close of a plan month. The locks are by calendar month.

### M3. Spool of failed money writes

- **Where.** Files named by `spend_event_retry_paths()` (`budget.py:109`; by search only).
- **What.** When a money write fails, the whole row is appended to a spool file so it can be
  posted later. If the spool also fails, the call raises (`budget.py:100-125`).

### M4. `savings`

- **Where.** The ledger database (`guard.py:132-136`).
- **Columns** (I): `ts`, `day`, `project`, `source`, `amount`, `cv`, `amount_nano`.
- **Written by.** `record_saving` (`guard.py:140`). It refuses source `plan` (`:91`, `:147-152`):
  the code holds the value of plan-served work on the `est_chat_usd` side instead.
- **Does not cover.** What plan usage would have cost at API prices (rule 13). Avoided overage as
  its own kind.

### M5. `decisions`

- **Where.** The ledger database (`routing_audit.py:86-95`).
- **Columns** (I): `ts`, `day`, `project`, `intent`, `basis`, `requested_model`,
  `requested_effort`, `chosen_model`, `chosen_effort`, `counterfactual_usd`, `actual_usd`,
  `saved_usd`, `why`, `reason_class`, `call_id`, nano copies.
- **Written by.** `record_call`, with the same cost in both money columns and a saving of 0
  (`calls.py:849-865`); `record_decision` (`guard.py:294`).
- **Read by.** `shed_summary` (`guard.py:453-483`), which works out avoided overage on read.
- **Defects.**
  - M5-a. A call counts as "served free" when `actual_usd` is 0 or less (`guard.py:474`). With a
    plan lane price that test no longer says what it means.
  - M5-b. The class of a decision is taken from the start of the `why` text (`guard.py:438-450`).

The target adds `decision_id` as its key; its indexes and the optional `call_id` reference
cardinality are in the target model's supporting-table matrix (pull request 24).

### M6. `cost_predictions`

- **Where.** The ledger database (`calibrate.py:144-150`).
- **Columns** (I): `job_id`, `ts`, `label`, `model`, `transport`, `n_req`, `est_in`,
  `est_out_max`, `predicted_usd`, `user`, `project`, `actual_in`, `actual_out`, `actual_usd`,
  `actual_calls`, `paired_ts`.
- **What.** The forecast for a batch job and, later, what it really used.
- **Target contract.** `job_id` is the key. Its indexes and batch-job reference cardinality are
  in the target model's supporting-table matrix (pull request 24).

### M7. Batch gate tables

- **Where.** `gate_ledger`, `gate_eval_history` (`bulkgate.py:120-127`); `gate_calls`,
  `gate_latency` (`:443-450`); `batch_jobs`, `offload_pending` (`batch_tracker.py:56-71`).
- **Columns of `gate_ledger`** (D): `sig` (the batch signature), `model`, `estimated_at`,
  `est_usd`, `est_count`, `tested_at`, `test_n`, `verified`, `updated_at`.
- **Does not cover.** Whether the price behind `est_usd` was exact or estimated. An approval.
- **Target contract.** `gate_ledger`, `gate_eval_history`, `gate_calls`, `gate_latency`,
  `batch_jobs` and `offload_pending` each have a stated key, indexes and reference cardinality
  in the target model's supporting-table matrix (pull request 24).

### M8. Provider totals by day

- **Where.** Computed on demand, not stored locally. `truth.rows` returns day, provider and
  dollars from the providers' own usage and cost interfaces (`truth.py:19-34`), and can push them
  to a server (`:37-66`).
- **Read by.** `build_close` (`close.py:24-72`), which sums them per month and adds a run-rate
  forecast. It closes no plan month and locks nothing.
- **Does not cover.** Bill lines kept as rows. A match between a bill line and money rows.

## 8. Caches and settings

### K1. Receipt cache

- **Where.** `receipt_cache.json` in home (`receipt_tally.py:25`, `:90-91`).
- **Keys.**
  - `est_value_by_source` (D, `receipt_tally.py:112-149`): per source `today`, `week`, `month`,
    `asof`, `cells`, `by_day`. Three writers, one per transcript source
    (`plan_usage_basis.py:9-13`).
  - `routed_lane_value` (D, `lane_value.py:65-107`): per lane `by_day`, `activity_by_day`,
    `unpriced_by_day`, `asof`. `lane_value_asof` (`lane_value.py:123`).
  - 40 days of detail are kept (`receipt_tally.py:87`, `lane_value.py:32`).
- **Defects.**
  - K1-a. Lane value prices all 40 days with today's price (`lane_stamp_pricing.py:4-12`) and
    with cached tokens fixed at 0 (`:76`).
  - K1-b. The two keys hold two different valuations of plan usage. They are not compared and not
    merged (`lane_value.py:13-14`).
  - K1-c. The receipt shows the month's value as a multiple of the fee (`receipt_tally.py:834`).
    With plan lane prices that multiple has no meaning.

### K2. Rollup tables

- **Where.** The ledger database. By search only. Names: `spend_daily_rollup`,
  `spend_daily_project_rollup`, `spend_daily_push_rollup`, `spend_daily_receipt_est_rollup`,
  `spend_daily_receipt_activity_rollup`, `spend_daily_project_est_rollup`,
  `receipt_daily_settlement_rollup`, `receipt_basis_totals`, with their state and change tables.
- **What.** Sums of `spend_events` and `calls` by day, rebuilt from those tables. Not a source.
- **Could not determine.** Which money columns each rollup carries. Any new money column needs a
  check of each.
- **Target contract.** The target model's supporting-table matrix names every rollup, state,
  dirty, schema, source, frontier and change table, with its key, indexes and reference
  cardinality. Pull request 24 checks the full inventory. Rollups remain rebuildable views;
  they do not create bill evidence or money rows.

### S1. Caps and other money settings

- **Where.** `config.json` in home; each key may have an environment variable. The decided target
  is one settings file beside the keys file, with environment variables as overrides only.
- **Declared keys** (D): `caps.per_batch` (default 75, `config_schema.py:150`),
  `caps.realtime` (default 50, `:153`), `caps.intent_caps` (`:156`), `caps.intent_cap_window_s`
  (`:165`), `caps.total.*`, `caps.llm.*`, `caps.external.daily`, `caps.compute.*`, `caps.meta`
  (`:172-192`), `caps.on_breach` (`:183`), `pricing.refresh_days` (`:251`),
  `pricing.prices_override` (`:1061`), `balances.refresh_hours` (`:268`),
  `routing.max_plan_fraction` (`:485`), `plan_admission.*` (`:500-509`), `budget.backend`,
  `budget.db_path` (`:966-974`).
- **Defects.**
  - S1-a. Read but not declared: `subscription.lane_plans`, `subscription.lane_prompt_budget`,
    `subscription.anthropic_invoice_csv`, `lanes.headroom_refresh_hours`,
    `plan_admission.overage_status_ttl_s`, `advisor.prompt_lane_selfuse_cap_frac`
    (`lane_economics.py:407-413`), `balances.compare_models` (`lane_economics.py:351-358`).
  - S1-b. Setting text calls a plan lane free (`config_schema.py:185`). B2 counts 570 lines
    in 106 files under the source tree that hold a zero-dollar whole amount. Which of them call a plan
    lane free has not been judged.

## 9. What has no home today

| Fact the rules need | Rule | Today |
|---|---|---|
| A price row dated to the instant, with a source and a label | 1, 6, 8, 10 | dates only; 1 of 75 models dated; no label |
| A negotiated rate kept apart | 10 | none |
| A recorded difference between sources, with a 10% alarm | 1, 11 | printed, not stored; no 10% test |
| The plan the user holds: provider plan, account, fee, billing day, term | 3, 4 | one total, or name and amount |
| What a provider publishes about a plan: limits, weights, time-of-day rule | 4 | none |
| A plan month with its fee row | 4, 5 | none (an invoice import only) |
| Every reading, with its time | 4 | the latest, plus 60 samples |
| An allowance estimate in weighted units, with its method | 4 | a median of unweighted tokens |
| A plan lane price per token type, never zero | 4 | 0.0 on the row; a blended figure for display |
| Real and estimated dollars on one row, with a label | 2, 5, 6 | one amount per row |
| The kind of a usage row, and unknown tokens kept unknown | 5 | free text; 0 by default |
| A month-end close for a plan: used, not captured, unused | 4, 5 | none |
| A hold for a paid batch whose price is only estimated | 7 | none |
| Savings at API prices as a separately labelled figure | 13 | stored as `est_chat_usd`; no separate display from guarded savings |
| Bill lines and their match to rows | 11 | totals by day, computed on demand |
| A correction that always keeps the original | 12 | `reverse` and `adjust` do; `delete` does not |
| Incurred charge and separately dated cash paid, including prepaid credit purchase, use, refund and expiry | 2, 3, 5 | no conserved credit-lot ledger or separate cash axis |
| Measured beneficiary use and independent plan-pool shares, with unused fee unassigned | 4 | no beneficiary or independent-pool attribution |
| Separate consumption and fee-allocation weights with weekly prediction accuracy | 4 | no fitted weights or accuracy record |
| Versioned waiting-cost time zone and piecewise schedule | 4 | no declared account schedule zone |

## 10. Could not determine

- What the live settings, state files and databases contain.
- Whether a plan call made through a provider's own tool is also counted by that tool's
  transcript miner. If it is, the same usage is valued twice.
- Which bucket label of each reader is which published limit.
- Whether each provider's percent is rounded or cut.
- The meaning of `lane_token_cost_maxima` (R4) and the columns of each rollup table (K2).
- The code not listed in section 1, including most of `gate.py`, `adapters.py`,
  `store/spend_search/ledger_read.py` and all of `generate/spend_capture/codex.py` and `chat.py`.
