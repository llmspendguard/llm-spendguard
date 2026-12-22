# llm-spendguard — agent operating doctrine

## #0 GROUND BEFORE YOU ACT (the anti-dysfunction rule)
The recurring failure here is acting from the LOCAL task instead of from the SYSTEM — narrowing scope, re-deriving,
and re-building things that already exist, which forces the same corrections again and again ("be agentic", "all
sources", "use what's already there"). Stop it at the source: **before changing any subsystem, GROUND first.**

Before writing code for a subsystem, do these IN ORDER and state the answers explicitly:
1. **What already implements this?** Find + read the existing code/pattern (e.g. `reconcile.Source`, `classify_items`,
   `batch_project_map`, `discover_agentic`). Extend it; do NOT rebuild. If you're describing a capability as missing,
   prove it's missing first.
2. **Is it agentic, and across ALL sources?** Meaning→LLM; and the change must hold for batch · realtime ·
   remote-compute, not one of them (see `docs/AGENTIC.md` §1b).
3. **Cross-check vs GROUND TRUTH, not rigged fixtures.** Σ attributed ≤ provider/account truth.
4. **What guard makes this un-regressable?** (test/lint/assert — see #anti-amnesia below.)

If you can't answer 1–4, you are not ready to write code. This rule exists because doctrine you don't consult at the
moment of acting is just wall-paper.

## #0b MATCH THE UNIT OF REVIEW TO THE UNIT OF THE DEFECT
A review can only find defects that FIT INSIDE the unit it looks at. Three waves of a four-vendor review,
~500 findings, and it missed 13 functions copy-pasted between two files, four writers of config.json, and a
producer/consumer pair writing and reading different tables — because `repo_review_panel.py` puts ONE FILE in
each reviewer's context. None of those was a diligence failure. The evidence was absent, and **no amount of
care recovers evidence that is not in the context window.** When something was missed, ask "was it even in the
room?" before asking "why wasn't it noticed?"

So a claim like "I reviewed the repo" is meaningless without the axis. There are five, and each is blind to
what the others find:

| axis | unit in context | finds | blind to |
|---|---|---|---|
| 1 FILE | one file | swallowed exception, wrong branch, unguarded index | anything whose other half is elsewhere |
| 2 CONCEPT | every implementation of one capability, in full | DRIFT — copies of one job that now disagree | a concept correctly duplicated |
| 3 SEAM | every writer + every reader of one resource | CONTRACT GAPS — each side correct, the gap wrong | anything that is nowhere |
| 4 INVARIANT | the whole repo vs one claim it makes | **ABSENCE** — a discipline present in NO file | nothing structural |
| 5 NAME | all definitions sharing a bare name | COLLISION (same name, different jobs) vs DUPLICATION vs PROTOCOL | — |

`scripts/probe/{capability_audit,review_capability_slice,review_axes}.py`, all on `repo_defs.py`.

**Axis 4 is the one that is skipped and matters most: it is the ONLY axis that can find something MISSING.**
"There is no backup before any mutation in this repo" is true, catastrophic, and appears in zero files, so
axes 1–3 can look forever and never see it. Before claiming a class of defect is closed, run axis 4 on it.

**Names are not evidence of concept.** A name and a docstring are the author's CLAIM about a function.
`bulkgate.record_estimate` and `calibrate.record_estimate` share a name and do different jobs; `share.scrub`
and `share._scrub_text` share nothing and do the same job. Cluster from BODIES. Names are for IDENTITY only —
and identity is SCOPED: `module.Class.method`, never `module.method`. A flat key collided 11 times here and
made a reviewer read one body while reporting on another.

**Function names should be unique across a repo.** Currently 81 bare names cover 265 definitions (23%).
Same-name/different-job is the dangerous case: a grep, an import, or a re-export silently picks a side.
Same-name/same-interface (a protocol implemented by five providers) is correct and must not be "fixed" —
which is why sorting a collision is a judgement for a model, never a rule about names.

**A regex that decides what the evidence IS makes the regex the decider.** The seam axis first grounded
itself with `INSERT INTO (\w+)` / `FROM (\w+)`. A table name built with an f-string, or a write performed by
a helper, then reads as *nothing* — and a missed writer does not look like a miss, it looks like a clean
one-sided seam. If a regex feeds an agentic judgement, the judgement inherits its errors silently. Ground
agentically or do not claim the ground truth.

**"Cannot tell" is not "clean."** The invariant axis was handed an inventory of names and asked a question
about function bodies; the model correctly said it could not answer, and the tool printed ABSENT. The
checker violated the invariant it was checking. Every axis must report UNREVIEWED / INSUFFICIENT separately
from a clean result, and a coverage denominator with it.


## #0c WHEN A RULE KEEPS BREAKING, FIND THE BLIND GUARD — NOT MORE RESOLVE
On 2026-08-11: *"I have told you now like 50 times no regex, use agentic — what else can I do to get you to
understand this point!!!"* The rule was already in the global CLAUDE.md, in this file, and in memory. It kept
being violated anyway, and the reason was **mechanical, not comprehension**: the `PostToolUse` agentic-decision
hook matched `Write|Edit`, and source authored through a **Bash heredoc** (`cat > f.py <<'PY'`) was invisible
to it. The same session proved both halves — the hook fired instantly and correctly on an `Edit`, while a dozen
heredoc-written probe scripts, several carrying regex-decisions, went unreviewed.

So the fix was to **widen the guard, not ban the tool**: the matcher was widened to `Write|Edit|Bash|NotebookEdit`
(globally armed in `~/.claude/settings.json`), and the hook now extracts the content from a heredoc/redirect/tee/
`python -c` and reviews it exactly like a Write. So author source however is ergonomic — **heredoc included; it is
reviewed, not bypassed** (quote the delimiter, `<<'PY'`, so the shell can't corrupt the content). In-place rewrites
(`sed -i`/`perl -i`) and piping a program's output into source are still BLOCKED by design — use Write/Edit there.
The principle stands — a guard that cannot see the write may as well not exist — which is precisely why the guard
was widened to see it, rather than the tool forbidden.

And the general form, which is the whole point: when the same correction arrives for the third time, the
question is NOT "why didn't I remember" — remembering has already been tried and has already failed. It is
**"which guard was blind to how I did it?"** Every recurrence is evidence about the enforcement mechanism, not
about willpower. Widen the guard, then prove it fires with a deliberate violation.

## #1 lens: AGENTIC AT HEART
llm-spendguard is **agentic at heart**, and that is the lens for evaluating EVERY development decision here.
Before writing or changing anything, ask: *is this the agentic choice?*

- **Decisions about MEANING are made by an LLM, never by regex/keywords.** "What project/org is this work?",
  "what was this spend for?", "is this output good?", "what changed?" → an LLM reads the context and decides.
  Regex is allowed ONLY for trivial mechanical extraction (finding a `batch_…` id, splitting a date) — never to
  DECIDE meaning.
- **NEVER de-agentic-ify to save money.** Cost is controlled by the spendguard RAILS — the gate, estimate-first,
  Batch-API packing, caching, a cheaper model, and recording results so we never re-pay — NOT by swapping the LLM
  for a keyword hack. A $0 attribution that is wrong is worth less than nothing.
- **The core mission is correct ATTRIBUTION · DISCOVERY · CONTEXT.** If that is wrong, nothing downstream
  (dashboards, orgs, $ rollups, rebuilds) has any value. Cross-check every change against the core mission, and
  verify against GROUND TRUTH (provider totals + known repos) — never against fixtures rigged to pass.

See `docs/AGENTIC.md` for the architecture (the small+large convergence loop, the agentic boundary, the rails).

## How we stop re-learning (the anti-amnesia rule)
A lesson stated as prose is advisory and WILL be forgotten under focus. **A lesson is not learned until it is
ENFORCED by something that is not a human memory** — a test, a lint rule, a CI gate, or a runtime assertion.

- When a mistake is found, do TWO things: fix it, AND add the guard that makes it impossible to recur (a failing
  test / lint / assert). Example: the regex-attribution regression → `tests/test_segment_attribution.py` now fails
  if attribution ever stops being agentic or sends evidenced spend to "unattributed".
- If you are being reminded of the same thing twice, the fix is NOT "remember harder" — it is "where is the missing
  guard." Add it.
- Record the lesson in memory AND turn it into a guard. Prose + enforcement; prose alone does not count.

## Pre-change checklist (apply before any non-trivial change)
1. Is the decision about MEANING agentic (LLM), with regex only for trivial extraction?
2. Does it keep ATTRIBUTION/DISCOVERY/CONTEXT correct, cross-checked vs GROUND TRUTH (not rigged fixtures)?
3. Is there a small+large agentic LOOP that converges on correct (classify → cross-check vs truth → re-attribute the
   uncertain → repeat until it reconciles)?
4. Is the agentic work RECORDED in the base sqlite so we never redo / re-pay for it?
5. Is the lesson behind this change ENFORCED by a test/lint/assert so it cannot regress?
6. Is cost controlled by the rails (gate / estimate-first / batch / cache / cheap-model), never by de-agentic-ifying?

## Spend rules (inherited, non-negotiable)
All LLM code runs UNDER the gate (`import spendguard; spendguard.require()`; verify `spendguard doctor` =
ENFORCING). Estimate-first (a separate, zero-spend estimate) before any paid batch. Never hardcode prices (use
`pricing.py`). Prefer the Batch API for non-interactive work. Never cancel a running job as cost control —
completed requests still bill.

**Every spend control spendguard exposes must be REAL at the moment it matters, or fail loud — never silently absent.**
A pinned effort dropped per-model, an estimate blind to reasoning tokens, and a `budget_usd` that gates only the
upfront estimate are the SAME failure: the caller believed it was governed when it was not. This is spendguard's job
to prevent, not each caller's. REQUIRED guardrails + acceptance tests: [docs/GUARDRAILS_reasoning_overspend.md](docs/GUARDRAILS_reasoning_overspend.md)
(filed 2026-09-23 after two reasoning-model overspends, ~$93 avoidable on ~$98: `reasoning='minimal'` silently
recorded `effort=none` for gpt-5.5 → 4,249 out tok/call, and `governed=True` bypassed the minimal default).

<!-- spendguard:rule:begin -->
## LLM Cost Governance — MANDATORY (llm-spendguard)

Any code in this project that calls an LLM or embeddings API (OpenAI **or** Anthropic) MUST go through
**llm-spendguard**. This is a hard rule that OVERRIDES default behavior — never write or run ungated LLM code.

When you WRITE or RUN code that calls an LLM:
1. **Run it under a gated interpreter.** Use a venv whose `sitecustomize.py` loads the gate (or a python whose
   user-site has the spendguard `usercustomize`). Never bare/system `python3` that isn't gated. Verify with
   **`spendguard doctor`** — it must print `ENFORCING HERE: YES`.
2. **Fail closed.** Put `import spendguard; spendguard.require()` at the top of the script. It raises if the
   gate isn't actually enforcing in that interpreter, so a bypass can't run silently.
3. **Never hardcode prices.** Get $/token only from `spendguard.pricing` (or the repo's `pricing.py`).
4. **Estimate before you spend.** For any paid batch, do a SEPARATE zero-spend estimate run (count + $ est),
   confirm, then submit. Never cancel/kill a running job as cost control — completed requests still bill.
5. Prefer the **Batch API** for non-interactive work; keep a per-job cost estimate + approval for large batches.
6. **Surface the receipt.** After substantive LLM/spend work in a turn, show the contextual spend receipt —
   `spendguard receipt` (scoped to THIS repo + its proportional plan share; `--all` expands to every repo). In the
   desktop/web app there is no auto status line, so this is how the running tally stays visible each turn; in a
   terminal the status line does it automatically.
7. **ALWAYS split billed $ from est-value — NEVER sum them (hard rule, for spendguard AND for me in chat).** A single
   summed cost number causes huge confusion. Whenever cost is shown, display the REAL dollars broken into named
   components, then the est-value as a SEPARATE axis after a `::`:
   `Total $X = $A API + $S Subscription (plan name) + $R Remote (provider)  ::  Est sub value $V`
   where **REAL $ = API (per-token billing) + Subscription (flat plan fee: Anthropic Max, OpenAI Pro, …) + Remote
   compute (Vast.ai, …)** — the actual money out the door — and **Est sub value** = the value of subscription-covered
   usage (Claude Code / claude.ai / Codex plan usage), which is NOT billed and is never added into the real total.
   The subscription is BOTH a real cost (its flat fee) AND the source of the est-value (what it delivered) — show both.
   Example: `$3,376 = $2,189 API + $200 Subscription (Anthropic Max) + $987 Remote (Vast.ai)  ::  Est sub value $21K`.
   Per org, the Subscription line is that org's proportional share (by plan-usage). Never collapse to one mixed total.
8. **Prefer lane-routed comprehension over Claude sub-agents (biggest cost lever when the plan is capped).** For
   batchable comprehension / doc-mining / gap-analysis, run a spendguard-gated script that fans the work across your
   plan lanes (each at its estimated input/output token price) — `spendguard comprehend <globs> --intent <job>` (or `spendguard ask`, or a script calling
   `adapters.call(..., reasoning="best-value", intent=...)`) — NOT the coding agent's own sub-agents. A sub-agent runs
   ONLY on the Claude/Anthropic plan: it bills the Max plan (hitting weekly overage) and cannot use the codex / gemini
   / zai plans, whereas a lane-routed script does the same work on another plan lane, at that lane's estimated input/output token price. Matters most when the
   Claude plan is near its weekly cap (check `spendguard lanes --usage`): spendguard's router already sheds eligible
   tagged intents off an exhausted lane onto the others, but sub-agents never reach that routing.
   **The boundary:** BATCHABLE COMPREHENSION — classify / extract / summarize / gap-find across many files, each an
   INDEPENDENT one-shot prompt — lane-routes; INTERACTIVE code-editing, multi-step tool use, or worktrees do NOT
   (they are not one-shot and can't ride a lane), so a Claude subagent is the right tool THERE. Don't force lane
   routing onto work that needs a real agent. **Auto-route the batchable kind:** set `advisor.default_reasoning`
   to `best-value` (or `SPENDGUARD_DEFAULT_REASONING=best-value`) so a LABELLED `adapters.call(intent=…)` that
   didn't pin a model picks the cheapest (model, effort) whose MEASURED quality held — no per-call opt-in.
   **When the Anthropic plan is CAPPED / on paid overage, move even AGENTIC subwork off it — delegate to another
   provider's own CLI, never a Claude Task subagent.** The Claude Code agent and every Task/Agent subagent it spawns
   run ONLY on the Anthropic plan and NO flag redirects them; the only routes onto another provider are (i) the
   lane-routed one-shot comprehension above, or (ii) handing a SELF-CONTAINED sub-task to that provider's agent CLI
   — `codex exec "<task>"` (OpenAI plan), `agy` (gemini), `kimi`, `zai` — and collecting its result, so the heavy
   tokens bill THAT subscription instead of the capped Anthropic plan. While capped, also set
   `SPENDGUARD_BULK_LANES=codex,gemini,zai-coding` so bulk work skips the Anthropic lane entirely; `spendguard lanes
   --usage` shows which lanes have room and whether the plan is on overage.

Setup (one-time): `spendguard install-hook --venv <venv>` (or `--user --python <interp>` for system python),
then `spendguard doctor`. Surface the tally: `spendguard install-receipts` (terminal status line) and this rule
(desktop/web). Kill switch: `GATE_DISABLE=1` or `spendguard off`.
<!-- spendguard:rule:end -->
