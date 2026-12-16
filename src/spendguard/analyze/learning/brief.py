"""spendguard brief — turn "this is what we need to do" into a confirm-or-correct PLAN.

You won't recite the six things that make cost-work go well; this PRE-FILLS them with defaults grounded
in YOUR history + the advisor's learnings, so it's one glance to confirm or correct (not an interrogation).
The six: intent · quality-bar+verification · scale · budget · output-format · test-vs-prod. It also pulls
the advisor's per-intent recommendation (cheapest config that held quality) and what to AVOID (denylist),
and points at the next command. Deterministic + free; `--llm` adds a caged reasoner pass to infer fields
from the task text when history is thin.

  spendguard brief --task "re-type the new RXNORM drug codes into baseconcepts"
"""

from ...capability_cli_parsing import add_registered_cli_argument
import re
import argparse


def _slug(task):
    return re.sub(r"[^a-z0-9]+", "_", (task or "").lower()).strip("_")[:40] or "task"


def _known_intents():
    from spendguard.store.spend_search.ledger_read_accessors import resolve_read_known_call_intents as read_known_call_intents
    return [row[0] for row in read_known_call_intents(include_empty=True)]


def _match_intent(task):
    """Best existing intent by word overlap with the task; else a new slug. An AMBIGUOUS match — 2+ existing intents
    TIE for the top overlap — is REFUSED (returns no match → the caller mints a new slug), never resolved
    first-hit-wins: a task→intent mapping is a clear parse or a fresh slug, never a guess between equals."""
    toks = set(re.findall(r"[a-z0-9]+", (task or "").lower()))
    scored = [(len(toks & set(re.findall(r"[a-z0-9]+", it.lower()))), it) for it in _known_intents()]
    scored = [(s, it) for s, it in scored if s > 0]
    if not scored:
        return None, False
    top = max(s for s, _ in scored)
    winners = [it for s, it in scored if s == top]
    if len(winners) > 1:
        return None, False                  # AMBIGUOUS — 2+ intents tie for the top overlap → refuse, don't guess
    return winners[0], True


def _defaults(intent, task):
    from ... import calls, callio, learn, models, config
    rows = [r for r in calls.cost_summary(intent)]                 # (intent, model, jobs, cost, good, bad)
    rates = callio.good_rates()
    # per-model cost + quality for this intent
    permodel = []
    for it, m, jobs, cost, good, bad in rows:
        gr = rates.get((it, m)) or {}
        bad_for = models.ineffective(m, intent)
        permodel.append(dict(model=m, jobs=jobs, cost=cost or 0,
                             # `cost or 0`, matching the field above. A None cost with jobs>0 raised here
                             # while the row beside it recorded 0 — two readings of one number in one dict.
                             per=((cost or 0) / jobs) if jobs else None, good=gr.get("good_rate"),
                             denied=bool(bad_for)))
    primary = max(permodel, key=lambda d: d["jobs"], default=None)
    # recommend: cheapest non-denylisted model with acceptable/known quality; else primary
    cands = [d for d in permodel if not d["denied"] and d["per"] is not None]
    # `primary` is the most-USED model, which may have per=None (no cost recorded, or zero jobs). It is a
    # fallback for "who to recommend", not a promise that a $/job figure exists — and the caller formats
    # rec['per'] with :.4f, which raises on None. A recommendation with no cost is still a recommendation;
    # it just cannot quote a price.
    rec = min(cands, key=lambda d: d["per"]) if cands else primary
    denylist = [d["model"] for d in permodel if d["denied"]]
    ins = learn.insights(intent=intent)[:3]
    sample = ""
    from spendguard.store.call_corpus import decompress_retained_text
    with callio.config.ledger_op('callio', callio._ensure_callio_schema) as ledger_read_handle:
        for (stored_output,) in ledger_read_handle.execute(
            "SELECT output FROM call_io WHERE intent IS ? OR intent IS ?",
            (intent, None if intent == "(none)" else intent),
        ):
            output = decompress_retained_text(stored_output)
            if output:
                sample = output[:90]
                break
    hist_cost = sum(d["cost"] for d in permodel)
    qbar = "UNVERIFIED — set a golden set / judge (no quality labels for this intent yet)"
    if rec and rec.get("good") is not None:
        qbar = f"≥ {100*rec['good']:.0f}% match to the reference (historical for {rec['model']})"
    return dict(permodel=permodel, primary=primary, rec=rec, denylist=denylist, insights=ins,
                sample=sample, hist_cost=hist_cost, qbar=qbar, daily_cap=config.daily_cap())


def brief(task, intent=None, run_llm=False):
    matched, known = (intent, True) if intent else _match_intent(task)
    intent = matched or _slug(task)
    d = _defaults(intent, task) if known or intent else {}
    rec = d.get("rec")
    print(f'brief — "{task}"\n  intent: {intent}  ({"matched from history" if known else "NEW — no history yet"})\n')
    print("PROPOSED PLAN (confirm, or tell me what to change):")
    print(f"  1. intent         {intent}")
    print(f"  2. quality bar    {d.get('qbar', 'define how good is checked (golden set / judge)')}")
    print(f"  3. scale          {_scale_default(task, d)}")
    print(f"  4. budget         estimate-first; "
          # `is not None`: a measured $0.00 of history is evidence (everything so far was cached or
          # free), and telling the user to 'set a ceiling' instead discards a real measurement. Same
          # for a daily cap of $0, which is the STRICTEST cap there is and read as no cap at all.
          f"{('historical ~$%.2f for this intent' % d['hist_cost']) if d.get('hist_cost') is not None else 'set a ceiling'}"
          + (f"; daily cap ${d['daily_cap']:.0f}" if d.get("daily_cap") is not None else ""))
    print(f"  5. output format  {d.get('sample') or 'specify the exact shape (terser = cheaper)'}")
    print("  6. test vs prod   TEST first (pilot + estimate), then promote the winner")
    print("\nADVISOR (per-intent history):")
    if rec:
        q = f"good {100*rec['good']:.0f}%" if rec.get("good") is not None else "quality UNVERIFIED"
        # `per` can be None (a `primary` fallback when every history row had jobs==0, so there is no per-job
        # cost); formatting None with %.4f raised. Show the cost only when it is known.
        _per = rec.get("per")
        _cost = f"~${_per:.4f}/job" if _per is not None else "cost n/a"
        print(f"  recommend: {rec['model']}  ({_cost}, {q})")
    if d.get("denylist"):
        print(f"  AVOID: {', '.join(d['denylist'])}  (proven ineffective for this intent)")
    for it, lesson, src, conf, _ev in d.get("insights", []):
        # An insight with no recorded confidence is still an insight. Formatting None with %.2f raises
        # and takes the whole brief down, so absence prints as absence and the lesson still shows.
        print(f"  [{conf:.2f}]" if conf is not None else "  [ -- ]", (lesson or "")[:90])
    print(f"\n  → next: spendguard experiment --intent {intent} --model <cheap> ...  then  spendguard promote ...")
    print("  (I'll proceed on these defaults unless you change a line.)")
    if run_llm:
        _llm_refine(task, intent)
    return dict(intent=intent, known=known, rec=rec)


def _scale_default(task, d):
    m = re.search(r"\b([\d,]{2,})\b", task or "")
    if m:
        return f"{m.group(1)} items (from your task)"
    if d.get("primary") and d["primary"].get("jobs"):
        return f"~{d['primary']['jobs']} jobs (historical for this intent)"
    return "how many items? (drives batch/packing/tier)"


def _llm_refine(task, intent):
    from ... import calls, config
    META = "spendguard"
    try:
        from ... import adapters, plan_admission
        sysmsg = ("Given a short task description, propose the 6 briefing fields (intent, quality_bar, "
                  "scale, budget, output_format, test_or_prod) as terse defaults. <120 words.")
        _meta = plan_admission.ready_meta_model(config.advisor_model())   # off a capped plan to a READY provider
        with calls.context(intent=f"{META}:brief"):
            r = adapters.call(_meta, f"Task: {task}\nIntent: {intent}", sig=f"{META}:brief", system=sysmsg)
        if not r["error"]:
            print("\n  LLM-inferred defaults (caged):\n  " + (r["text"] or "").replace("\n", "\n  "))
    except Exception:
        pass


def main(argv=None):
    ap = argparse.ArgumentParser(prog="spendguard brief")
    add_registered_cli_argument(ap, 'brief/brief.main/ap/--task')
    add_registered_cli_argument(ap, 'brief/brief.main/ap/--intent')
    add_registered_cli_argument(ap, 'brief/brief.main/ap/--llm')
    a = ap.parse_args(argv)
    brief(a.task, intent=a.intent, run_llm=a.llm)
    return 0
