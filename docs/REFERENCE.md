# Reference — configuration, pricing, and every subsystem

The complete knob-by-knob reference: environment variables, caps by resource class, how pricing is layered and
kept fresh, the config file, the learned estimator, the learning advisor, observability, extending to any SDK,
and what de-identification does before anything leaves the machine.

This lives here rather than in the README so the front page stays readable; nothing was dropped in the move.

## Knobs (env)
`GATE_CAP=<$>` (default 75) · `GATE_ALLOW=1` (permit one over-cap run) · `GATE_DISABLE=1` (off for one run)
· `GATE_RT_BUDGET=<$>` (per-process realtime ceiling, default 50) · `SPENDGUARD_HOME=<dir>` (data/flag/log location,
default `~/.spendguard`) · `SPENDGUARD_ENV=<path>` (.env for keys)
· `SPENDGUARD_RECEIPTS=off|footer|flow|verbose` (inline-receipt verbosity, default `flow`; also `receipts.level` in config.json)
· `SPENDGUARD_RECEIPTS_SINK=stderr|stdout|file:<path>` (where the auto-receipt goes, comma-sep; also `receipts.sinks`)
· `SPENDGUARD_CC_DIR` / `SPENDGUARD_CODEX_DIR` (override the Claude Code / Codex session dirs for est-value mining)
· `SPENDGUARD_NO_AUTOINSTALL=1` (don't gate on `import spendguard`) · `SPENDGUARD_REQUIRE=1` (fail-closed import —
raise if an SDK is present but the gate can't enforce) · `SPENDGUARD_ALLOW_ANON=1` (allow team push with a
non-email contributor; off by default so anon ids can't create phantom members)
· **batch-1 gate:** `GATE_BATCH1_MIN` (req count = "large", default 50) · `GATE_BATCH1_USD` (or ≥ this $, default 5)
· `GATE_BATCH1_DAYS` (look-back for a prior test, default 14) · `GATE_REQUIRE_BATCH1=1` (refuse, don't just warn) ·
`GATE_NO_BATCH1=1` (disable) — warns/refuses a large batch for an intent with no recent realtime/batch-1 test

## Caps by resource class (LLM · compute · total)
Beyond the per-batch cap, spendguard tracks **cumulative** spend caps split by *what's spending* — so you can
set a tight LLM sub-limit under a higher overall ceiling. Each class has a `daily` and a `monthly` window
(`null` = off), stored in `config.json` under `caps`, with an env override for every one:

| Cap | Config (nested or flat) | Env | Behaviour |
|---|---|---|---|
| **LLM** daily / monthly | `caps.llm.{daily,monthly}` | `GATE_LLM_DAILY` · `GATE_LLM_MONTHLY` | **HARD — gate-enforced** (OpenAI + Anthropic calls hit the gate) |
| **Compute** daily / monthly | `caps.compute.{daily,monthly}` | `GATE_COMPUTE_DAILY` · `GATE_COMPUTE_MONTHLY` | **alert-only** (remote-compute / vast.ai launches don't pass through the gate — surfaced in the report + dashboard) |
| **Total** daily / monthly | `caps.total.{daily,monthly}` | `GATE_TOTAL_DAILY` · `GATE_TOTAL_MONTHLY` | overall ceiling (LLM + compute) |

These need `budget.backend = sqlite` (the cross-process ledger). The **legacy flat `caps.daily` / `caps.monthly`**
still work and are honored as the **total** ceiling. (Config storage accepts either the nested `caps.llm.daily`
or the flat `caps["llm.daily"]` form — see `config.class_cap` / `config_schema.py`.)

## Pricing: layered, broad, low-maintenance
Prices load in layers, lowest→highest precedence — so you get **~2,300 priced models across 80+ providers** for
free, your hand-verified rates always win, and you can override anything:

1. **LiteLLM community dataset** (breadth + freshness) — `spendguard sync-prices` fetches
   [LiteLLM's CI-maintained `model_prices_and_context_window.json`](https://github.com/BerriAI/litellm/blob/main/model_prices_and_context_window.json)
   (a ~2,700-entry dataset; the ~2,300 entries that carry a token price become priced models, 80+ providers),
   validates it (refuses an empty/bad fetch), and caches it to `~/.spendguard/litellm_prices.json`. Read from
   cache only — **no network at import**.
2. **Curated `prices.json`** (shipped in the package) — your verified models (gpt-5.5, opus-4.8, …) override LiteLLM.
3. **User override** — `~/.spendguard/prices.json` / `.yaml` / `$SPENDGUARD_PRICES` wins over everything.

If nothing loads, a built-in table in `pricing.py` is the final fallback (never breaks). Run `spendguard sync-prices`
once (and periodically) to refresh; that's the primary freshness mechanism — `check-prices`/`refresh-prices` are backups.

## Configuration

**Where everything lives.** `pip install llm-spendguard` installs only the **code** (into your environment's
`site-packages`). All of your **config + data** lives under **`~/.spendguard/`** (override with `SPENDGUARD_HOME`) —
created by `spendguard init` and at runtime, **never by pip**. You only ever edit **two** files; the rest is
auto-generated (logs, ledger, caches). Keep the ledger and audit logs for their records.

| file | what it is | you edit? |
|---|---|---|
| `config.json` | caps · `gate.enforce` · `deid` · budget · saas settings | ✎ **yes** (or `spendguard init`) |
| `keys.env` | secrets — LLM / vast.ai / org keys | ✎ **yes** (paste your keys) |
| `saas.json` | team/org connection, if you connect one | `init --connect` |
| `email.json` | daily-report email (optional) | `init` |
| `prices.json` | your price overrides (optional; wins over the shipped table) | optional |
| `spend.db` | the SQLite spend ledger (when `budget.backend=sqlite`) | auto |
| `gate_log.jsonl` · `realtime_log.jsonl` · `report.log` | audit logs | auto |
| `use_log.jsonl` · `use_log.jsonl.N.gz` | retained product-use starts and outcomes; numbered compressed segments are never age-pruned | auto |
| `identity.json` · `*_state.json` · `*_cache.json` | contributor id + caches/state | auto |
| `disabled` | kill-switch flag (`spendguard off` touches it) | auto |

The command line, MCP stdio and HTTP tool handlers, and web HTTP handler append to the same private use log.
`spendguard use-log` reads it, including compressed segments and unfinished starts. Records contain option names,
numeric and boolean values, text lengths, outcomes, and linked ledger call IDs; they omit prompt and header values.
`spendguard doctor` reports the log path, last record time, and any write failure.

A real **environment variable always overrides** the files (so prod / CI / secret-managers Just Work), and
`spendguard config` prints the resolved value + source for every setting. The two files you edit:

**① `keys.env` — secrets** (chmod 600). Loaded into the environment on `import spendguard`, so your **own**
`openai.OpenAI()` / `anthropic.Anthropic()` calls pick the keys up too — no separate export needed. Fill only the
blanks you use:
```bash
OPENAI_API_KEY=            # + ANTHROPIC_API_KEY / GEMINI_API_KEY / DEEPSEEK_API_KEY / DASHSCOPE_API_KEY
VAST_API_KEY=              # remote GPU compute (vast.ai), metered into the same ledger
RUNPOD_API_KEY=            # + MODAL_TOKEN_ID/MODAL_TOKEN_SECRET / LAMBDA_API_KEY — more GPU clouds, same ledger
SPENDGUARD_SAAS_KEY=       # team/org roll-up key from llmspendguard.com (optional)
```

**② `config.json` — operational (non-secret)**:
```jsonc
{
  "caps": { "per_batch": 75, "realtime": 50, "meta": 2.0,           // $ — meta = spendguard's own advisor budget
            "llm": {"monthly": null}, "compute": {"monthly": null}, "total": {"monthly": null} },
  "gate": { "enforce": "warn" },        // the estimate→test→run rail
  "deid": { "engine": "regex" },        // redact text that leaves this machine
  "saas": { "enabled": false, "visibility": "team", "sync_interval": "daily", "project": null }
}
```

**Enums (the exact strings):**
| setting | values | meaning |
|---|---|---|
| `gate.enforce` | `off` · `warn` · `block` | test-first rail — `off` = none; `warn` = log a "would-block" when a big batch runs without a fresh estimate+test *(default)*; `block` = hard-require estimate → test first |

### The test that authorizes a bulk run

`gate.enforce` requires a small sample before a big batch. What the sample must PROVE is an **output contract** —
declared once, checked against every item:

```python
from spendguard import bulkgate, output_contract

sig = bulkgate.sig("claude-sonnet-5", template_id="page_read", template_version="v3", prompt=PROMPT)
bulkgate.record_estimate(sig, "claude-sonnet-5", worst_case_usd, count)   # zero spend

bulkgate.test_job(sig, run_fn,                       # runs a <=preview_max sample
                  n=5,
                  contract=["patient_id", "findings"],   # required keys — the cheapest useful contract
                  items=pages[:5])                        # the REAL inputs it ran on

bulkgate.check_bulk(sig, model, count, est_usd,      # raises GateBlocked unless the above holds
                    contract=["patient_id", "findings"],
                    data_sig=output_contract.data_signature(pages[:5]))
```

**Contract forms** — required keys · `"json"` · a JSON-Schema-lite dict (`type`/`required`/`properties`/`items`)
· any callable returning a bool.

**What it enforces**

| condition | result |
|---|---|
| no `contract` and no `verify_fn` | recorded **UNVERIFIED** — nothing checked the output, so it authorizes nothing |
| any item fails the contract | `verified=False`; the block message quotes the first real failure |
| output only parses after stripping a fence/preamble | counted as **salvaged**, not clean — the downstream parser may not cope |
| the contract changed since the test | authorization expires ("tested v1, ran v2") |
| the test ran on different data | authorization expires (three toy rows ≠ the corpus) |

Every item of the sample is checked, not just the first — the failure that costs money is the one at item 400.
This is a **format** check; whether an answer is *correct* is a judgement and stays with the agentic quality path.
| `deid.engine` | `regex` · `presidio` · `off` | egress de-id — regex floor *(default)* · floor + Presidio NER · none |
| `saas.visibility` | `private` · `team` · `org` | how far your scrubbed roll-up goes (`private` = nothing leaves) |
| `saas.sync_interval` | `off` · `hourly` · `daily` · `weekly` | roll-up push cadence |
| `budget.backend` | `memory` · `sqlite` | per-process cap vs a shared cross-process ledger |

**Budgets:** `caps.meta` = spendguard's own advisor spend; `caps.{llm,compute,total}.{daily,monthly}` = your workload
ceilings; **per-repo** = tag the repo via `saas.project` (or a repo-local `.spendguard.json`) and set org/team caps
centrally in the dashboard. The full registry — every setting, default, valid options, secret-or-not — is
`src/spendguard/store/configuration/config_schema.py` (it drives `spendguard init` and `spendguard config`).

## Pricing configuration
The curated/override files use this structure (`src/spendguard/prices.json`, `~/.spendguard/prices.json`, or `$SPENDGUARD_PRICES`):
```json
{ "_meta": {"verified": "2026-06-13", "source": "https://…", "stale_after_days": 45},
  "providers": {
    "openai":    {"models": {"gpt-5.5": {"in_": 5.0, "out": 30.0, "cached_in": 0.5, "batch_in": 2.5, "batch_out": 15.0}}},
    "anthropic": {"models": {"claude-opus-4-8": {"in_": 5.0, "out": 25.0, "cached_in": 0.5, "batch_in": 2.5, "batch_out": 12.5}}}
  }}
```
Add a provider/model by adding an entry. A user-override file only needs the models it changes. `spendguard providers`
lists what's configured. If the config can't load, the built-in table in `pricing.py` is the fallback (never breaks).

## Pricing freshness
Prices drift, and a wrong price is the bug that started this project. `spendguard check-prices` shows the
`verified` date and flags the table **STALE** once it's older than `stale_after_days` (default 45); the daily
`spendguard report` prints the same warning. To refresh: re-verify against the `source` URL and bump the
`verified` date in `prices.json`. (A live fetch-and-diff against provider pricing pages is a planned addition.)

## Real-time budget
Batch cost is known before submit; real-time isn't (output tokens). So the real-time layer **accounts actual
usage after each call** (and logs it, so real-time spend shows in `report`) and **hard-stops before the next call**
once per-process cumulative spend crosses `GATE_RT_BUDGET` (default $50) — the runaway-loop guard.

## Email the report
`spendguard report --email` (or `--email-to addr`) emails the report so a scheduled run isn't missed.
Config lives in `~/.spendguard/email.json` (gitignored — safe for the secret) or env.

**Email needs a *gated* sender — this is universal, not a spendguard limitation.** Mail servers reject
unauthenticated senders, so every provider makes you prove ownership *somehow* before sending. Pick whichever
is least friction for you:

| Backend | What it takes (one-time) | DNS? | config |
|---|---|---|---|
| **Gmail / Workspace SMTP** | a 16-char app password (Google authenticates the send) | no | `{"host":"smtp.gmail.com","port":587,"user":"you@co.com","password":"<app pw>","to":"you@co.com"}` |
| **SendGrid (Twilio)** | "Single Sender Verification" — click a link in a confirm email | no | SMTP host `smtp.sendgrid.net`, or add a SendGrid backend |
| **Resend** | verify a domain (SPF/DKIM DNS records) for arbitrary recipients; or send only to your Resend signup email via `onboarding@resend.dev` | yes (for arbitrary recipients) | `{"provider":"resend","to":"you@co.com","from_":"reports@your-verified-domain","api_key":"re_…"}` |

**If it isn't configured, it gracefully no-ops** — `report` still prints (and the scheduled task still delivers in-app);
you'll just see `email not configured — skipping`. A *configured* backend that errors prints `EMAIL FAILED: <reason>`
(e.g. Resend's "verify a domain" message) without affecting the report. So leaving email unset is a fine default.

> **⚠️ Deliverability (shared senders land in spam).** Sending from a provider's *shared* address
> (e.g. Resend's `onboarding@resend.dev`) **sends fine but frequently lands in Gmail/Workspace Spam** — the
> domain has no alignment with yours, so receivers distrust it. The report *is* delivered; it's just filtered.
> Fixes, simplest first: **(1)** in Gmail, "Report as not spam" + a filter on the sender/subject set to
> *Never send to Spam*; **(2)** use **Gmail/Workspace SMTP** so it sends *as you* from inside Google (inbox, no DNS);
> **(3)** verify your own domain on the provider and send from it. Also note `api.resend.com` is behind Cloudflare,
> which 403s the default `urllib` User-Agent — spendguard sets one (don't strip it).

## Compare models (cost-per-result)
Run one prompt across providers and table **cost + latency + output** — spendguard's angle is
*cost-per-result* (for deep evals, use promptfoo). Real calls, metered by the gate:
```
spendguard compare --prompt "Summarize X in 3 bullets" \
  --models gpt-5.5,claude-opus-4-8,gemini-flash-latest,deepseek-chat,qwen-max --show
```
Built-in providers: **openai, anthropic, gemini, deepseek, qwen, z.ai (GLM)** (all but Anthropic via their
OpenAI-compatible endpoints, so the gate already meters them). **Keys live in ONE place: `~/.spendguard/keys.env`**
(created by `spendguard init`, chmod 600, loaded into the environment on `import spendguard`) — a real environment
variable always wins, so CI/secret-managers are never clobbered. Per provider: `OPENAI_API_KEY`,
`ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `DEEPSEEK_API_KEY`, `DASHSCOPE_API_KEY` (Qwen), `ZAI_API_KEY` (z.ai/GLM),
`MOONSHOT_API_KEY` (Kimi). **Add another in one line:**
```python
from spendguard.generate.execution.adapters import register_provider
register_provider("together", "https://api.together.xyz/v1", "TOGETHER_API_KEY", ("meta-llama", "mistralai"))
```

**First-class provider adapters (capture, not just `compare`).** Beyond the `compare` harness above, spendguard
ships dedicated **spend-capture** adapters that record real usage into the same ledger the SDK gate uses — priced
through `pricing.py`, fail-open, no double-counting:
- **Azure OpenAI** — already covered by the OpenAI-SDK gate (Azure uses the OpenAI SDK); LiteLLM-routed Azure
  traffic is deliberately skipped by the adapter below so it's counted once.
- **LiteLLM** — `spendguard.install_litellm()` (after `import litellm`) registers a success-callback that captures
  spend for **anything LiteLLM normalizes** (Bedrock, Vertex/Gemini, Cohere, Mistral, …) via LiteLLM's own
  computed cost.
- **AWS Bedrock (direct boto3)** — `spendguard.install_bedrock()` (after `import boto3`) patches botocore's
  dispatch to record `Converse`/`InvokeModel` token usage. Not needed if you go through LiteLLM.
- **Google Vertex / Gemini (direct google-genai)** — `spendguard.install_vertex()` (after importing the SDK)
  captures `generate_content` usage (sync + async). Not needed if you go through LiteLLM.

Each adapter auto-wires at startup **only if its SDK is already imported**; the explicit `install_*()` call is the
reliable path (it force-imports and wires) since these are heavy/optional deps the startup gate won't force-load.

## Whole-file prompts (`spendguard.llm_files`) — the input-completeness guard
The mirror of the output guard (a truncated reply is never read as a short answer): a prompt must never silently
carry a **truncated file**. `llm_files.attach_whole(path)` / `attach_many(paths)` read the WHOLE file **by path**
(so a caller cannot pre-truncate), stamp a header the model also sees — `--- FILE: <name> (<lines> lines, <bytes>
bytes, sha256:<12>, COMPLETE) ---` — and reconstruct the source byte-for-byte before returning, raising
`PartialFileError` (fail closed) or `FileNotFoundError` rather than ship a starved prompt. Route files through the
one sanctioned call path and the caller has no way to truncate at all:
```python
import spendguard
# files=[…] assembles each WHOLE, stamped, self-verified file into the prompt via attach_many:
r = spendguard.generate.execution.adapters.call("claude-opus-4-8", "Find the bug in these:", files=["a.py", "b.py"])
```

### Let spendguard choose the model + effort — `reasoning="best-value"`
Pass `model=None`, `reasoning="best-value"`, and an `intent`, and spendguard resolves the cheapest `(model, effort)` whose
**measured** quality holds for that intent (from `advise.ranked` — $0, no LLM), swaps to it, **pins** it (the
utilisation bandit can't re-swap), and tries the matching configured $0 subscription lane before its metered API
twin (unless metered fallback is disabled). With no measured basis for a selection, the resolver reports that in
its provenance rather than inventing evidence. Learn the per-intent effort
first with `spendguard effort-titrate <intent>` (estimate-first); apply it fleet-wide via the same call path.
```python
import spendguard
r = spendguard.generate.execution.adapters.call(None, "Adjudicate this edge case …",
                             reasoning="best-value", intent="edge-adjudicate")
# r["best_value"] records the measured selection and its provenance.
```
No `intent` (or `sig`) at all? best-value INFERS one agentically from the prompt — it classifies the prompt against
your known recorded intents (never a fresh invented label, since only a known intent has evidence to rank on) and
proceeds on that; a genuinely novel prompt honestly keeps your named model. The choice records `intent_inferred` in
its `considered` provenance.

When `advisor.default_reasoning="best-value"` (or `SPENDGUARD_DEFAULT_REASONING=best-value`) is configured, a
labelled, unpinned call with no explicit `reasoning` takes the same best-value path. Every other `model=None` call —
plain, `metered_only`, or `no_substitution` — resolves to `advisor.default_model` when configured, otherwise to the
catalog's cheapest **priced chat** model (currently `gpt-5-nano`). Because that candidate set is priced, this is a
metered-capable API default, not a subscription-lane or Codex-daemon shortcut. An empty/broken catalog with no
configured default raises `ModelSelectionContractRefused`; there is no hardcoded fallback model.

Pins are orthogonal: `metered_only=True` skips every lane and uses the named metered API model;
`no_substitution=True` prevents changing the named model; `measurement=True` pins `(model, effort)` for a measurement
and implies `no_substitution`. Consequently `measurement=True, model=None` raises
`ModelSelectionContractRefused`: an unnamed arm cannot be measured. This is also the deliberate exception to
`call()`'s normal result contract: it returns a `CallResult` (a `dict` whose keys are also attributes) on success and
ordinary failure, but intentional `SpendGateRefused` subclasses propagate instead of being converted into a result.

Lane model ids are configuration, not constants in the router. The current catalog/configured families are Codex
`gpt-5.6-luna` / `gpt-5.6-sol`, Claude Code `claude-haiku-4-5` / `claude-opus-4-8`, Gemini
`gemini-3.8-flash-low` / `gemini-3.8-flash-high`, and Z.AI Coding `glm-5.3`; verify the live declaration with
`spendguard lanes --catalog` because `advisor.lane_models` is the runtime source of truth.

Pricing remains catalog-owned. In the current generated tables, `gemini-3-flash` is $0.50 input / $3.00 output per
million realtime tokens and $0.25 / $1.50 in batch; do not copy these rates into code—query `pricing.py`.
**Ensure-success input** — `call()` accepts the kwargs you naturally reach for and translates them, instead of a
cryptic `TypeError`: `intent=` (alias for `sig`, the job-type tag advise/best-value/attribution key on),
`effort=` / `reasoning_effort=` (alias `reasoning=`). Spendguard owns the output-cap NAME and VALUE through
autotune/output_budget and the model catalog. Callers MUST NOT pass `max_tokens`, `max_output_tokens`, or
`max_completion_tokens`: these deprecated compatibility arguments are ignored with a one-time warning.
The canonical reasoning parameter wins if both are passed; a genuinely unknown kwarg fails **loudly with
guidance** (it names the accepted params) rather than being silently dropped. Every provider call is also bounded at
wall-clock by `timeout_s` — a client-side cancel that stops the request and its billing, so a slow high-reasoning
model (kimi-k3, glm) can never wedge the caller.

### Requirement-aware judging (`bakeoff`/`effort-titrate --requirement-aware`)
When you bake off models or titrate effort, `requirement_aware=True` swaps the generic good/bad judge for the
two-tier **requirement judge** (`requirement_judge`): a reasoner first extracts each prompt's own success
REQUIREMENTS (the testable criteria a correct answer must meet), a cheap SCREEN model rules each output against them,
and an OPUS **adjudicator** rules only the calls the screen flags as not-confident (an agentic self-assessment, not a
score cutoff). The extracted criteria are stamped into the measurement receipt's rubric — reusable context for future
runs. The estimate accounts for the extra cost as a ceiling; `adjudicator_model` overrides the opus tier
(`config.advisor_adjudicator_model()`, default Opus 4.8).

## Call context & cost-per-good-result (opt-in)
Metered calls carrying an intent have cost-and-intent rows written for per-intent caps, unless `SPENDGUARD_NO_LEDGER=1` disables ledger rows.
The cost+**quality** corpus features and prompt/output-derived content are opt-in: enable `calls.enabled`
(+ `calls.store_prompts` for snippets and the implicit signal).
- **Tag intent:** `with spendguard.context(intent="loinc-typing", chain="run-42"): ...`
- **Quality is deferred** — you can't judge an output when it's made, but the *next* call reveals it:
  - *automatic ("used"):* a later call in the same chain that reuses an output marks it good.
  - *explicit / judge:* `spendguard.feedback(call_id, ok=True, source="judge")` — capture the verdicts you already produce.
- **`spendguard calls`** → per intent: calls, $, good%, and **$/good (cost-per-good-result)** — the efficiency metric.

Real-time calls are recorded automatically (caller, prompt/output snippets, latency); batches record job-level.

### Smart attribution (a clean P&L, no manual bookkeeping)
Every charge is tagged on **two orthogonal dimensions**, so you can slice spend by either without bookkeeping:
- **WHO** — `org → team → contributor`, which **rolls up** the hierarchy. The contributor is set per install
  (default: git `user.email`); the org/team is resolved server-side from the connection key.
- **WHAT** — `project · intent · resource` (the repo/work, the labeled task, and whether it's LLM or
  remote-compute GPU).

Tagging is automatic: a project is inferred from the repo/cwd, refined by the call corpus's intent/caller and
the conversation that ran each batch; remote-compute rows route by instance label. The still-ambiguous
remainder can be resolved by a small, **capped, estimate-first** LLM pass (never auto-run). The result is a
clean P&L by team / project / intent with no manual entry. (Mechanism: `tag.py` cascade, `signal.py` per
project·intent·model roll-up, `conv.py` batch→conversation attribution, `saas.py` `org→team→user` push.)

## Learned cost estimator — *spendguard learns to estimate YOUR work correctly* (`spendguard calibrate`)
The naive estimate (input ≈ len(prompt)/4 · output = max_tokens · flat price) misses in a predictable,
per-activity way: models rarely fill max_tokens, tokenizers differ, batch ≠ realtime, caching lands.
`calibrate` closes the loop with the actuals spendguard already captures — per (activity, model) quantile
calibrations (output-fill, out-per-in, $-residual, input-ratio) with empirical-Bayes shrinkage across an
exact → model → global hierarchy. Zero LLM spend per estimate; prices only from `pricing.py`; every answer
carries its confidence (`level`, `n_obs`). Verified by a held-out backtest (`calibrate backtest`) that must
beat naive MAPE — on the reference corpus: overall 18%→10%, worst cells 2978%→23%.

**The org learns together** (`calibrate push` / `calibrate fetch`, auto on the daily report when a team
server is connected): each member shares only SUFFICIENT STATISTICS — per (label, model, transport,
quantity) `{n, p50, p90}`, labels de-identified, never prompts/outputs/$ — and pulls back the n-weighted
org aggregate. The org's experience becomes each member's estimation PRIOR; your own history always sits
on top (an exact-label org cell outranks your generic cross-model pools, never your own cell evidence).
Visibility-gated: `visibility=private` shares nothing.

Any job runner wires in with three calls — **no spendguard-side changes per consumer**:
```python
from spendguard import calibrate, calls

est = calibrate.estimate("stage:describe", n=1200, model="gpt-5.5", transport="batch",
                         est_in_tokens=prompt_tokens, est_out_max=max_tokens)   # plan with p50/p90
calibrate.record_estimate(job_id, "stage:describe", "gpt-5.5", est["p50_usd"],
                          est_in=prompt_tokens, est_out_max=max_tokens, n=1200, transport="batch")
with calls.context(intent="stage:describe", chain=job_id):                      # exact pairing key
    run_the_job()          # the gate captures the actuals; `spendguard report` pairs + sharpens nightly
```

## Learning advisor — *recommend considering history* (Layer 1 deterministic · Layer 2 LLM)
- **`spendguard advise [--intent X] [--plan MODEL]`** — pure-SQL ranking of your corpus by `$/good` (or `$/M out`
  when quality isn't labeled yet), confidence-weighted, with caveats. No LLM, no spend.
- **`spendguard backtest --as-of DATE`** — replays `advise` as of a past date (would it have caught known-good calls?).
- **`spendguard backfill`** — seeds the corpus + learning graph from your real batch ledgers (no spend).
- **Layer 2 (its own, *caged*, LLM use)** — every op is **estimate-only by default**; `--run` spends, and each paid
  call is tagged `intent=spendguard:*` so it hits a **separate meta budget** (`caps.meta`, default **$2/day**), is kept
  out of your workload budget, and is excluded from the corpus it analyzes:
  - **`spendguard mine`** — synthesize confidence-scored **insights** + learning-graph nodes from the evidence (reasoner).
  - **`spendguard optimize [--intent X] [--plan MODEL]`** — an actionable recommendation citing evidence + insights (reasoner).
  - **`spendguard reconstruct`** — judge a bounded sample of recovered call I/O for quality → real `good%`/`$/good`.
  - **`spendguard review`** — **practice audit**: judges whether usage was *smart*, not just what it cost. Assembles a
    context bundle (cost + quality + token-ratio + sample I/O + linked chat notes) and emits **conditional** insights
    (IF task_class/regime THEN action BECAUSE mechanism) — needs no ground truth, so it's robust where output-judging isn't.
  - **Models are configurable:** `advisor.model` (reasoner, default Opus 4.8) · `advisor.judge_model` (judge, default
    Haiku 4.5) — any priced model / provider. Run any op without `--run` to see the projected cost first.

### Cold start, quality corpus, living insights, collective learning
- **`spendguard bootstrap`** — the cold-start process: mine **all** history (ledgers → intents → graph → provider I/O →
  conversation) for free, then estimate the caged reasoning. One command, history → corpus → insights.
- **`spendguard fetch-io`** — recover the **real prompts+outputs** from the providers (OpenAI batch input/output files,
  streamed with early-stop; Anthropic results within 29 days) into a bounded `call_io` sample. **Zero token cost.**
- **Live capture (opt-in) — `callio.capture_live=on` / `SPENDGUARD_CAPTURE_LIVE=1`.** `fetch-io` only recovers work
  that ran as a provider **batch**; a **realtime/lane-only** intent (a $0-lane fan, a `metered_only` refuter) never
  becomes a batch, so it left **no bodies** to recover and `bakeoff`/`effort-titrate`/`advise good%` refused it. With
  this on, `adapters.call` records each **served workload** call's prompt+output into `call_io` **as it runs** —
  full-fidelity (replayable, not the judge's 800-char snip), **workload-only** (`spendguard:*` meta + untagged skipped),
  **bounded** per (intent, model), and **contained not cut** (a prompt too large to keep whole is skipped + named, never
  stored as a replay-poisoning partial). OFF by default because full bodies are privacy-sensitive; turn it on, run the
  estate's real work for a while, then `bakeoff`/`effort-titrate` can sample those intents. (`callio.live_snip_chars`
  sets the whole-fidelity bound; the calls are also tagged by `intent`/`sig` — see the attribution note above.)
- **`spendguard validate`** — **living insights**: re-checks each learning against the current corpus and moves it through
  its lifecycle (corroborated → `active` + confidence up; cited model gone / gap inverted → `refuted`/`superseded`). The
  advisor weights by *current* confidence + status, so stale advice sinks as data grows.
- **`spendguard insights {list,export,import}`** — **collective learning, opt-in + scrubbed**. Export *abstracts* insights
  into generalizable rules (keeps task_class/regime, model names, ratios; strips `$` amounts, intent names, evidence) and
  **previews exactly what would leave**. Import brings community rules in as **low-trust priors** that must be locally
  corroborated by `validate` before they sway the advisor.

> **On quality:** a cheap call that fails quality is wasted money, so cost-per-**good**-result is the metric. Two signals are
> trustworthy: **approach-quality** (`review` — needs no ground truth) and **outcome** (the conversation showing an output was
> used or redone). Judging output *correctness* in isolation is **not** reliable (an LLM can't verify a value it has no ground
> truth for) — spendguard quarantines such labels rather than trusting them.
- **Post-event mining (deterministic, zero spend)** — recover what the live recorder missed:
  - **`spendguard mine-history {intents,graph,git}`** — reconstruct each batch's **intent** from repo artifacts
    (`*batch_id*.json` + a size-bounded content scan of `data/`), add causal graph edges (`preceded`,
    `derived_from`), and read git history for cost/fix signals. `--apply` writes; report-only otherwise.
  - **`spendguard mine-conv {index,synth}`** — mine session transcripts for cost decisions. `index` is cached
    (deterministic); `synth` is the caged reasoner turning the top decision snippets into `source='conversation'`
    insights (estimate-first). Reconstructs your actual playbook (packing, never-cancel, price-basis errors, …).

## Cross-LLM queries (`spendguard.ask`) + the honest Result contract
Ask N models the same prompt through one gated, governed, honest surface — external callers use this instead of
reaching into vendor internals:

```python
import spendguard
r = spendguard.ask("Review this file for bugs.\n\n" + src,
                   vendors=["anthropic:claude-opus-4-8", "openai:gpt-5.5", "moonshot:kimi-k3", "zai:glm-5.3"],
                   n=4, schema=FINDINGS_SCHEMA, budget_usd=0.50)
if not r.complete:
    print("partial coverage:", r.by_vendor)   # honest — some vendors may have failed
for text in r.answers:                         # ONLY ok results; a failure is never in here
    ...
```
- `n=` picks how many of the vendors to use (the first N). `mode="all"` waits for everyone; `mode="first"`
  returns as soon as `require` answer. `budget_usd` refuses (`BudgetRefused`) BEFORE spend if the metered
  estimate exceeds it — or if a metered vendor can't be priced at all (an unknown price is not a $0 price).
- **`spendguard serve`** exposes the same surface over localhost HTTP (`POST /ask`, `GET /health`,
  `GET /metadata`) — `AskResult.as_dict()` on the wire, safe by default (localhost-only; a network bind needs a
  Bearer token).

**The Result is TYPED and honest.** Exactly one kind (`ok`) carries text; `Result.text` RAISES on any other, so a
truncated or empty body can never be read as a successful answer. Failure kinds:

| kind | meaning | retried? |
|---|---|---|
| `ok` | a complete answer | — |
| `truncated` / `empty` | cut off / HTTP 200 with zero chars | no (deterministic) |
| `refused` | provider policy/safety rejection | no |
| `transport_error` | connection reset / broke | **yes** |
| `overloaded` | 429 / 529 — rate-limited/overloaded | **yes** (honors `Retry-After`) |
| `payload_rejected` | 400 / 413 / 401 / 403 — bad, oversized, or unauthenticated request | no (permanent) |
| `deadline_exceeded` | didn't answer within the total deadline | no (budget already spent) |
| `governor_unavailable` | refused at admission because the governor itself failed (for example its shared rate store); the error names the failure | no (the rate window already retried a busy or locked store before refusing) |
| `unfunded` | the account cannot pay (402/429 + billing message) | no (a human must act) |
| `schema_violation` | ok body that failed the declared JSON Schema | no |

Transient classes (`transport_error`, `overloaded`) auto-retry with **full-jitter exponential backoff** bounded by
the *total* deadline; the Result records how many `attempts` it took.

**Every non-ok Result carries full failure detail** a caller can log verbatim (a failed vendor NEVER carries
`text`): `kind`, `error` (exception class+message), `http_status`, `provider_error` (the provider's own body,
truncated), `elapsed_s`, `attempts`, `finish_reason`, `in_tok`/`out_tok`, `text_head` (a peek at any partial
body), `run_id`. `AskResult.as_dict()` serializes these under exactly those names.

## Observability (feed your existing stack)
spendguard emits an event per gated call — it's the *enforcement* layer, not another dashboard; route the
events to whatever you already run. Three sinks, all optional, none ever block or break the gate:
- **In-process callback:** `spendguard.on_event(lambda e: log(e))`
- **Webhook:** `emit.webhook` in `~/.spendguard/config.json` or `$SPENDGUARD_WEBHOOK` — POSTs the event JSON (Slack, your collector, …)
- **OpenTelemetry:** `emit.otel: true` / `$SPENDGUARD_OTEL` — a `spendguard.cost_usd` counter (needs `opentelemetry-sdk`)

Event shape: `{ts, kind: batch|realtime, provider, model, cost, decision}`. Webhook/OTel run on a background
daemon thread (drop-if-flooded), so even high-volume real-time calls aren't slowed; callbacks run inline (keep them fast).

## Extend to any SDK (zero required deps, fail-open)
spendguard ships with the OpenAI + Anthropic overlays, but the gate is generic — you can put **any** SDK under
it without adding a dependency:
1. **Intercept it:** `spendguard.register(module_path, ClassName, method, gate_fn)` patches that SDK's call
   method (e.g. `register("cohere", "Client", "chat", gate_fn)`). Write a small `gate_fn` that reads the request
   shape and estimates cost; add the model's prices to the table (`prices.json` / your override).
2. **Add an OpenAI-compatible provider in one line** (for `compare` + metering — most providers expose one):
   `from spendguard.generate.execution.adapters import register_provider; register_provider("together", "https://api.together.xyz/v1", "TOGETHER_API_KEY", ("meta-llama", "mistralai"))`.
3. **Emit anywhere:** route the per-call event to a webhook, OpenTelemetry, or an in-process callback
   (`spendguard.on_event(...)`) — see [Observability](#observability-feed-your-existing-stack).

All of it is **fail-open** (an estimation/patch error logs and lets the call proceed) and needs **no required
dependencies** — the SDKs and OTel are optional extras.

## Privacy — what leaves this machine (de-identification)
Nothing leaves until you opt in past `visibility=private`, and the roll-up itself carries only **scrubbed
aggregates** — never prompts, outputs, or `$` amounts. The little prose that *does* sync (generalizable insight
rules, git commit subjects, a caged "what was accomplished" summary) passes through a deterministic **de-id floor
at the wire**: emails, phones, SSNs, credit cards (Luhn-checked), IPs, API keys / bearer tokens / JWTs, and
private-key blocks become typed tags (`<EMAIL>`, `<API_KEY>`, …) — while the generalizable signal (ratios like
"26x", model names) is kept. Configurable + opt-in:
- `deid.engine=regex` — the built-in floor (default, **zero deps**).
- `deid.engine=presidio` — adds Microsoft Presidio NER for names / locations / dates (`pip install
  llm-spendguard[deid]`; if it isn't installed it degrades to the floor and warns once — egress is never blocked).
- `deid.engine=off` — no redaction (a deliberate footgun for fully-trusted private data).

De-id is local, fails **open toward privacy** (on any error the floor still runs), and is a tool *toward* HIPAA
Safe Harbor — not compliance by itself (you still need a BAA). It's a safety/extraction step, so it's regex + NER,
not an LLM — the agentic decisions (project / intent / quality) stay with the model.
