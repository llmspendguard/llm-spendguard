# INTENT — llm-spendguard (client)

**What this is.** llm-spendguard is an *active spend manager and LLM-use optimizer with agentic forensic
accounting*. It runs where the work happens — a CLI, an import-time gate, routing/admission controls, and a local
ledger — and acts before work spends: enforce the cap, choose the least-cost measured-good route, shed work from a
capped plan, or delegate a self-contained task to another provider's CLI. It also answers three questions with
**evidence**, not numbers you have to take on faith:

- **ATTRIBUTION** — where did every dollar go? (project · org · conversation · model · intent)
- **DISCOVERY** — what spend happened that you didn't know about? (ungated calls, remote/GPU compute, pre-ledger history)
- **CONTEXT** — what was it *for*, and was it worth it? (the job, the outcome, quality-at-cost)

**The mission is that those three are CORRECT.** If attribution/discovery/context are wrong, nothing downstream —
dashboards, org rollups, savings claims — has any value. Every number is cross-checked against **ground truth**,
never against fixtures rigged to pass: the provider's bill for what was paid, the provider's own price page for list
prices, and known repositories for attribution.

**The lens — the FinOps agent for AI compute.** The north star is one governance layer that sits between any caller
— human · agent · code — and **all AI compute**, and does four things so every user reliably and easily gets the
best result at the best economics:

- **OBSERVE all** — every call and every dollar recorded, transparent, attributed.
- **ENSURE all** — test/eval and capability-aware routing so no real cost is wasted (never pay for an unusable
  shape; never pay twice; estimate before spend; fail closed).
- **OPTIMIZE all** — best-value across the full surface: realtime + batch, plan lanes (each at its estimated input/output token price) + metered, and
  **remote compute** (GPU fleets like Vast.ai) — not tokens alone. "FinOps for tokens" is really **FinOps for AI
  compute**; the three REAL-$ components (API + Subscription + Remote) are exactly that scope.
- **ADVISE** — proactively suggest how to use spendguard itself so callers reach best-value the easiest, most
  robust way (not just answer when asked).

**Reliability is the load-bearing adoption invariant — a cross-cutting guarantee, not one feature.** The value is
"one way to call AI compute," but no caller can be *forced* to route through a single seam; they align only if
spendguard is **provably 100% reliable** and never makes the result worse. So reliability is proven across every
surface, not asserted — and the way adoption is won is **measured-then-enforced, or made the obviously-correct
choice by the value it delivers.** Every promise above (observed · ensured · optimized · reliable · saved) must be
a FACT the system proves — a measured loop, a gate, a guard — because a $0 attribution that is wrong is worth less
than nothing, and advice that doesn't actually save is noise. The current reliability gap this is closing: a strict
schema a plan lane can't guarantee used to churn and fall back reactively (the caller's `metered_only=True` band-aid);
capability-aware routing + the whole-job contract (`run_jobs(jobs, goal)`) move that decision into spendguard so the
caller states intent, not routing params.

**What it does.**
1. **Gates every LLM/embeddings call.** `import spendguard; spendguard.require()` fails **closed** — ungoverned code
   can't run silently. Estimate-before-spend on every paid batch; never hardcode a price (only `pricing.py`).
2. **Actively optimizes where work runs.** `plan_admission.py` + `route_utility.py` shed eligible work from capped,
   overage, or operator-selected `advisor.shed_lanes` onto ready plan lanes (each at its estimated input/output token price); `best_value.py` selects the
   cheapest `(model, effort)` whose measured quality holds; and `vendor_call.served_substitute` resolves an unserved
   request to the best served model inside the anchor-rate ×1.25 economic bound, ranked by catalog per-token rate.
   If capped work needs a real agent, `spendguard delegate` (`delegate_router.py`) hands the self-contained task to
   codex/gemini/zai/kimi's CLI — never a Claude subagent.
   At the API boundary, an unnamed labelled best-value call delegates `(model, effort)` selection to that measured
   frontier. Every other `model=None` call resolves to the configured default or the catalog's cheapest priced chat
   model. An unnamed measurement is refused, because a measurement must name what it measures. A missing price alone
   never refuses a call: the price is estimated and labelled as an estimate, caps are checked against the high end of
   that estimate, and a paid batch with only an estimated price waits for the operator's approval.
   `metered_only`, `no_substitution`, and `measurement` are explicit pins, not routing hints.
3. **Reconciles the local ledger to the provider's real bill** across **batch · realtime · GPU**, and **reconstructs
   realtime spend WITHOUT a provider admin key** — agentically, from conversation token records — so you know your
   realtime spend even when the provider offers no cooperation.
4. **Attributes every charge agentically** to project/org/conversation. Decisions about *meaning* are always an LLM's,
   never regex.
5. **Records EVERY call and guarantees delivery.** Every call — a metered success, a plan-lane hit, or a failure — lands
   on the queryable ledger with its full forensic outcome (kind · http_status · provider_error · retry_of · attempts ·
   disposition); a failure is never dropped (that was the foundational gap this program closed). A durable work queue
   retries a **TRANSIENT** fault (transport / overloaded) up to 10× while a **DETERMINISTIC** one (bad payload, refusal,
   unfunded, truncation, empty, schema) fails **fast** — no wasted retries. A deliberate spend refusal is a first-class
   outcome (**GATE_REFUSED**), NEVER retried against the cap that refused it; an unknown provider is PREFLIGHT_UNMET,
   never a KeyError re-run. Exhaustion after the retries is **LOUD**. A periodic planner predicts a 429 from the backlog
   vs the vendor's TPM ceiling and **paces or batches BEFORE it happens**.
6. **Keeps model facts CURRENT and SOURCED, never guessed.** Price · token upper-bounds · capabilities (vision / response
   schema / function-calling / …) are one authored record per model (`model_catalog`, the SSOT; `prices.json` is
   generated, never hand-edited). List prices come from each provider's own pricing page, with the date they took
   effect. LiteLLM, OpenRouter and other datasets are cross-checks, and a difference over 10% raises an alarm. Each
   price is a sourced **FACT**, because an LLM judge cannot know models past its cutoff. The org server's
   daily-refreshed `/v1/models` is the first place the client checks. When it is unreachable the client **FAILS OPEN**
   to the catalog it shipped with and says how old that copy is. A local sync from LiteLLM is a cross-check and never
   replaces a provider-sourced price, so every machine prices the same call the same way.
   The authored record owns a row `as_of` that advances only when its tracked price/capability payload changes; cache
   and server-ingest clocks are distinct. The same global facts have a no-login human surface at `/catalog`.
7. **Runs warm shared MCP daemons and reports fleet health.** Long-lived per-tool daemons serve many sessions
   (`mcp_server.py` and the provider daemon modules); `fleet.py` compares each live consumer's loaded version with the
   green pointer and reports stale consumers.
8. **Reports optimization outcomes end to end.** `guard.py` keeps guarded savings (measured + counterfactual) as a
   third axis and separates shed effectiveness into estimated avoided overage and quota-preserved value. Avoided
   overage is its own kind of estimate: it is recorded separately from plan-lane estimates, stays an estimate until a
   bill proves it, and is never shown as real dollars. `saas.py` sends those outcomes and fleet/client status to the
   server for the website.

**Three cost axes, never one blended total.** Real dollars are named components — API (per-token) + Subscription
(flat plan fee) + Remote (compute). Estimated subscription value is separate after `::`. Guarded savings (measured +
counterfactual) is a third, separate axis. None of the three is summed with another.

**What it is NOT.** Not a proxy or gateway (it gates in-process). Not the dashboard — that's the **server**
(`llm-spendguard-server`), which aggregates what this client pushes and **never recomputes a cost**. Not a heuristic:
cost is controlled by the *rails* (gate · estimate-first · batch · cache · cheap-lane), never by swapping the LLM for a
keyword hack. A $0 attribution that is wrong is worth less than nothing.

**Load-bearing guarantees** (enforced by tests/lints/hooks, not memory — the invariants a well-meaning author could
silently betray while the code still "works"; the honestreview intent-alignment axis judges the repo against THESE):

- *Meaning is agentic.* Every judgement about CONTENT — attribution ("what work/project is this?"), quality ("is this
  output good?"), entity resolution, "did the model actually answer?" — is an LLM's; cost is NEVER lowered by
  de-agentic-ifying one. Regex/substring is only for PARSING a fixed CONTRACT: a model-id token, a batch id, a timestamp,
  a Retry-After header, OR **a provider's own structured failure signal** — the HTTP status code plus its documented
  error identifier (`insufficient_quota`, `content_policy_violation`, …) mapped to a delivery class (unfunded / policy /
  overloaded / transport / truncated). That mapping is CONSERVATIVE by construction: an unrecognized error stays a
  RETRYABLE transport fault, so a miss fails SAFE (a wasted retry, never a suppressed one or a masked charge) — it is
  reading the vendor's declared failure, not interpreting free prose or judging whether a 200-OK answer is *good*. Where
  any such parse could be AMBIGUOUS (two models named near one usage block) it is REFUSED and surfaced, never guessed
  first-hit-wins.
- *Fail closed.* `spendguard.require()` raises unless the gate is enforcing; ungoverned LLM code can't run silently.
- *Estimate before spend* (a separate $0 estimate on every paid batch; a projection over the cap REFUSES) · *never
  hardcode a price* (only `pricing.py` / the generated `prices.json`).
- *Every call is on the queryable ledger whatever its fate* — metered success, plan lane, or failure — with its full
  forensic outcome (kind · http_status · provider_error · attempts · disposition); a retry is its OWN row linked to the
  root (`retry_of`). A failure is never dropped.
- *Class-aware delivery.* Only a TRANSIENT fault (transport / overloaded) retries — up to 10× on the durable queue; a
  DETERMINISTIC one (payload / refusal / unfunded / truncation / empty / schema) fails FAST; a deliberate spend refusal
  (**GATE_REFUSED**) and an unknown provider (**PREFLIGHT_UNMET**) are NEVER retried. Exhaustion is LOUD.
- *No user sees a 429.* A universal admission layer paces per-vendor TPM, self-calibrates from 429 **and** success
  headers, and PARKS a rate-blocked task; a batch fan can't starve realtime of a governor slot; the planner predicts the
  ceiling breach and paces/batches BEFORE it happens.
- *A plan-only call never pays metered rates to RETRY an unsuitable task.* With `no_metered_fallback` (the `--refuse-billed` caller), a
  lane miss on an unsuitable task — empty / off-shape / oversized / a transient quota it resets from — stays an unbilled miss
  row, never a surprise metered charge. The ONE deliberate exception: a lane that is infrastructure-DOWN (auth expired /
  CLI crash / rejected model) still fails over (another plan lane first, then metered) — losing work to a dead lane is the
  silent-empty this program exists to kill. Which case it is a STRUCTURAL split on the miss reason (`lane_error`/`auth`
  vs an unsuitable-task reason), never a parse of the error prose (that is the agentic remediation's job).
- *spendguard OWNS the output budget.* The caller's `max_tokens` is IGNORED; the budget is the model's published ceiling,
  never below the 32K floor unless a lower one is authoritatively published — ONE home across every send path. The
  silent-truncation class is killed at the root.
- *Never truncate the evidence a judgement reads.* A reviewer / judge / classifier — and an embedding's input — is sent
  WHOLE (stream or chunk if large), never a silent head-slice.
- *Every spend control is REAL at the moment it matters, or fails LOUD.* A pinned reasoning effort is honored; an unsupported
  explicitly requested effort is translated to the nearest supported value with a visible warning, and requested and effective (sent) effort are recorded on the call row (never silently dropped); `budget_usd` is a running cap enforced at the CALL DOOR (not just the upfront estimate); a
  reasoning call is never cut mid-thought before its cost is measured; reasoning tokens are priced by the rule the
  provider publishes for that model and lane at the time of the call, and as output tokens only where that is the
  published rule.
- *Model facts are one SOURCED record* (`model_catalog` SSOT — price · limits · capabilities from each provider's own
  pages, cross-checked against LiteLLM and others; a verifiable FACT never a guess); every derived copy
  (`prices.json`) is GENERATED, never hand-edited.
- *One concept, one home* (the canonical-concern registry): a capability is implemented once, not re-derived per caller.
- *Names are unique and semantically true* across the repo.
- *A deliberate stop is never downgraded to a fail-open "keep going" or a fake success.* A spend refusal / deadline
  becomes a NON-RETRYABLE, non-ok outcome whose `.text` RAISES (GATE_REFUSED / DEADLINE_EXCEEDED) — recorded, never a
  silent retry or empty-read-as-success — and a fan/queue-level stop HALTS the batch.

**Cost is controlled by the RAILS** — the gate · estimate-first · Batch-API packing · caching · the cheapest
(model, effort) whose MEASURED quality holds (best-value, floor-preserving) · lane-vs-batch-vs-combo routing on each
route's cost, where a plan lane is priced at its estimated input and output token price (the month's fee divided by
the estimated allotment) and never at zero · capability-aware routing (a strict schema a plan lane can't guarantee goes to the vendor's enforcing meter) ·
the whole-job contract (`run_jobs(jobs, goal)` — hand spendguard the job set + goal; it plans, budget-gates, executes,
returns; the caller never hand-tunes metered_only/batch/lanes/model) — NEVER by swapping the LLM for a keyword hack. A
$0 attribution that is wrong is worth less than nothing.

Full operating doctrine: `CLAUDE.md`. Architecture: `docs/AGENTIC.md` (agentic attribution/reconcile) +
`docs/ARCHITECTURE.md` (gate/rails) + `docs/CANONICAL_CONCERNS.json` (one-home registry).

**Boundary with the server.** This client is **measurement + source of truth** (the gate, the reconcile, the forensic
attribution). The server is **aggregation + presentation + billing**. A cost is computed here, once, and pushed up as a
roll-up; the server stores `spend_micros` exactly as attested and never re-derives it. The one thing the server IS
authoritative for is **org POLICY**: spending caps it sets flow DOWN via `pull_policy` — *advisory* (the org's suggestion;
the dev's own local cap still wins — partner, not supervisor) or *enforced* (a hard ceiling the local config can only
TIGHTEN, never loosen). That is governance, not cost re-derivation: the org sets limits; the client still measures and
attributes every dollar itself. Guarded roll-ups pushed up are SCOPED to this connection's own project(s)/org — an org
that resolves to no projects pushes NOTHING rather than over-sharing (fail-closed, never fail-open).
