"""Deterministic advisor (Layer 1) — recommend *considering* history.

Rolls the `calls` corpus into per-model cost-efficiency (and, where quality is labeled,
cost-per-good-result), confidence-weighted; recommends; shows the delta vs your planned model; flags
caveats (no labels yet / confounds). `backtest()` replays the same logic AS-OF a past date — so you
can check it would have caught known-good decisions (pack it, Opus-cheaper, don't-cancel).

This is the evidence layer. The reasoning/LLM "learning advisor" (Layer 2) sits on top of this.
"""

from ...capability_cli_parsing import add_registered_cli_argument
import argparse
from pathlib import Path
from ... import config
from spendguard.store.spend_search.ledger_read_contracts import LEDGER_CALLS_TABLE
from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_read_table_exists as ledger_read_table_exists, resolve_read_advisor_evidence as read_advisor_evidence, resolve_stream_advisor_evidence


def _rows(as_of=None, intent=None, *, stream=False):
    if (not Path(config.db_path()).exists()
            or not ledger_read_table_exists(LEDGER_CALLS_TABLE)):
        return []
    return (read_advisor_evidence, resolve_stream_advisor_evidence)[stream](as_of=as_of, intent=intent)



# Weight given to a quality label from a row that never recorded a confidence at all (legacy rows, written
# before the field existed). Named rather than inlined so it is visible as a stated assumption: it is NOT
# what an explicit confidence of 0.0 means, and the two must never collapse into the same number.
_UNSTATED_CONFIDENCE = 0.7
_EVIDENCE_GAP_NOTE_TEMPLATE = ("EVIDENCE GAP — present in catalog; no measured evidence for intent `{intent}`; "
                               "not absent from the catalog.")
_EVIDENCE_GAP_REMEDY_TEMPLATE = "spendguard bakeoff --intent {intent} --candidates {model_id}"
_EVIDENCE_GAP_SECTION_LABEL = "unmeasured_for_intent (catalog models with an EVIDENCE GAP):"
_EMPTY_MEASURED_RANKING_EXPLANATION = ("the empty ranking is an EVIDENCE GAP, not evidence that no good catalog "
                                       "models exist.")


def unmeasured_catalog_models(intent, measured_model_ids):
    """Priced catalog ids with no measured row for this exact intent, by mechanical set difference."""
    if not intent:
        return []
    from ... import model_catalog, pricing
    catalog_ids = set()
    for bare_id, record in model_catalog.all_records().items():
        provider = record.get("provider")
        try:
            pricing.price(bare_id, provider=provider)
        except pricing.PriceUnknownError:
            continue
        catalog_ids.add(f"{provider}:{bare_id}")
    return [dict(id=model_id,
                 note=_EVIDENCE_GAP_NOTE_TEMPLATE.format(intent=intent),
                 remedy=_EVIDENCE_GAP_REMEDY_TEMPLATE.format(intent=intent, model_id=model_id))
            for model_id in sorted(catalog_ids - set(measured_model_ids))]


def _resolve_plan(plan, agg):
    """Which aggregated row the user's `--plan` names, or None.

    Rows are keyed `vendor:model` so two hosts of one model cannot merge. A user who types the bare model
    is answered when exactly ONE vendor in the data hosts it, and REFUSED when several do — naming one of
    them would be a recommendation about a vendor the user never chose. Same rule as pricing: when the data
    is ambiguous, say so and ask, rather than pick and look confident."""
    if plan in agg:
        return plan
    hits = [k for k, a in agg.items() if a["model"] == plan]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        print(f"  ⚠️ {len(hits)} vendors in this history host {plan!r} ({', '.join(sorted(hits))}) — "
              f"pass the qualified form to compare one of them.")
    return None


def evidence(as_of=None, intent=None, by_effort=False):
    """Aggregate the calls corpus into cost×quality per model. `by_effort=True` splits each model by the reasoning
    EFFORT it ran at — the extra axis the best-value selector titrates — keying per (vendor:model, effort) instead of
    per (vendor:model). The default (per-model, effort summed) is unchanged, so the advise CLI + recommend keep their
    shape; only a caller that asks for the effort split gets the finer rows."""
    agg = {}
    for row in _rows(as_of, intent, stream=True):
        prov, model, _intent, cost, intok, outtok, qual, qconf, effort = row.values
        # KEYED BY VENDOR AND MODEL. A bare model key merges two vendors' rows into one recommendation —
        # the same collision fixed in pricing.py, where 17 ids resolved to another vendor's rate. Here it
        # would blend a cheap host's cost with an expensive one's and rank the average. by_effort adds effort
        # to the key so two efforts of one model don't merge (the exact thing the effort axis exists to separate).
        eff = (effort or None) if by_effort else None
        key = (f"{prov}:{model}", eff) if by_effort else f"{prov}:{model}"
        a = agg.setdefault(key,
                           dict(provider=prov, model=model, effort=eff, jobs=0, cost=0.0, outtok=0, good=0.0, labeled=0.0))
        a["jobs"] += 1
        a["cost"] += cost or 0
        a["outtok"] = (a["outtok"] + outtok
                       if a["outtok"] is not None and outtok is not None else None)
        if qual:
            # A STORED CONFIDENCE OF 0.0 IS A JUDGEMENT, NOT A MISSING ONE. `qconf or DEFAULT` promoted the
            # labeller's explicit "I have no confidence in this" to the same weight as a normal label, which
            # is the opposite of what it says. Only a row that never recorded a confidence gets the default.
            w = qconf if qconf is not None else _UNSTATED_CONFIDENCE
            a["labeled"] += w
            if qual == "good":
                a["good"] += w
    return agg


def ranked(intent=None, as_of=None, by_effort=False):
    """The structured cost×quality ranking per (vendor:model) for an intent — the ONE computation behind both
    the `advise` CLI printer and the MCP `advise`/`recommend` tools, so the ranking can never drift between the
    surfaces (the #0b duplication trap). Best-first by $/good-result where any quality is labeled, else by $/M
    output (cost only). Each row: id ('vendor:model'), model (bare), provider, jobs, cost, out_tok, per_m_out,
    good_rate (None if unlabeled), per_good (None if no good result). Returns
    {scope, as_of, labeled, metric, pick, models:[...]}.

    `by_effort=True` returns one row per (vendor:model, EFFORT) — each row also carries `effort` — so the
    best-value selector can pick the cheapest effort that holds quality. `id` stays 'vendor:model' in BOTH modes
    (so plan-matching and the CLI are unchanged); the effort rides its own field, never fused into the id."""
    agg = evidence(as_of, intent, by_effort=by_effort)
    # TRUE LANE COST — a model that rode a $0 subscription lane recorded ~$0, but its tokens have a REAL amortized cost
    # (lane_economics: plan fee ÷ measured cap). Floor each arm's cost at out_tok × its lane's eff so best-value / the
    # bandit STOP ranking a plan lane as free (measured live: claude-code ≈ $15/Mtok, not $0). Read ONCE; a metered arm
    # (no lane for its provider) is unchanged, and the map is empty when no lane has converged economics — fail-open to
    # the prior $0-lane behaviour, never a crash. The WASTE reclaim stays a per-job route_economics call, not here.
    from ... import route_economics as _re
    import spendguard.manage.admission.admission_accessors as budget
    _lane_eff = _re.lane_eff_by_provider()
    # COST BASIS = the LEDGER (money of record), NOT the calls corpus. The corpus books a per-call cost that for a
    # lane-routed call is a metered-EQUIVALENT estimate — measured ~57x the ledger (one model: ~$1,019 corpus vs ~$18
    # billed/month) — so ranking on it ranks a fiction. Read the real billed $ per provider:model from the ledger; a
    # lane call reads ~$0 billed and is then FLOORED to its amortized plan-draw (out_tok x lane_eff) below, so a
    # $0-lane arm is priced at its true marginal cost. (A3 — the corpus stays the QUALITY + out_tok source only.)
    _billed = budget.resolve_billed_by_model(intent, as_of)
    _model_outtok = {}                                 # per provider:model total out_tok — to apportion a model's ledger
    for _a in agg.values():                            # $ across its effort arms (spend_events has no effort column)
        _mid = f"{_a['provider']}:{_a['model']}"
        previous = _model_outtok.get(_mid, 0)
        _model_outtok[_mid] = (previous + _a["outtok"]
                               if previous is not None and _a["outtok"] is not None else None)
    models = []
    for key, a in agg.items():
        mid = f"{a['provider']}:{a['model']}"
        model_billed = _billed.get(mid, 0.0)           # real billed $ for this (intent,) model from the LEDGER
        valuation_complete = a["outtok"] is not None
        if by_effort and _model_outtok.get(mid):       # split the per-model billed across effort arms by out_tok share
            cost = model_billed * a["outtok"] / _model_outtok[mid]
        else:
            cost = model_billed
            if by_effort and _model_outtok.get(mid) is None:
                valuation_complete = False
        lane_rate = _lane_eff.get(a["provider"], 0.0)
        _lane_true = float(a["outtok"]) * lane_rate if a["outtok"] is not None else None
        if _lane_true is not None and _lane_true > cost:
            cost = _lane_true                          # price the lane arm at its TRUE marginal cost, never a flat $0
        permout = (cost / a["outtok"] * 1e6) if a["outtok"] and valuation_complete else None
        good_rate = (a["good"] / a["labeled"]) if a["labeled"] else None
        per_good = (cost / a["good"]) if a["good"] and valuation_complete else None
        row = dict(id=f"{a['provider']}:{a['model']}", model=a["model"], provider=a["provider"], jobs=a["jobs"],
                   cost=round(cost, 6), out_tok=a["outtok"],
                   per_m_out=permout, good_rate=good_rate, per_good=per_good,
                   valuation_complete=valuation_complete,
                   labeled=round(a["labeled"], 3))     # confidence-weighted # of quality labels — the EVIDENCE STRENGTH
        if by_effort:                                  # behind good_rate/per_good, so a selector can refuse a thin arm
            row["effort"] = a.get("effort")
        models.append(row)
    labeled_any = any(m["good_rate"] is not None for m in models)
    _rankkey = ((lambda m: m["per_good"] if m["per_good"] is not None else 1e18) if labeled_any
                else (lambda m: m["per_m_out"] if m["per_m_out"] is not None else 1e18))
    models.sort(key=_rankkey)
    pick = models[0]["id"] if models and _rankkey(models[0]) < 1e18 else None
    # CHEAPEST PER TOKEN vs the $/good PICK — a factual CONTRAST, never a quality verdict. When the lowest-$/M-out model
    # is not the lowest-$/good model, surface BOTH with each side's MEASURED good_rate, so a reader scanning the
    # per-token column also sees the per-GOOD cost (low $/token ≠ low $/answer). The code asserts nothing about whether
    # the cheaper model is "wrong" — that is a quality judgement the mechanical "cheapest ≠ pick" test does not license
    # (a 99%-good cheaper model is a fine choice; a 36%-good one is the trap a caller hit). The reader judges from the
    # numbers shown. Only when quality is labeled (else there is no good_rate to contrast) and the two models differ.
    cpt = None
    if labeled_any and pick:
        priced = [m for m in models if m["per_m_out"] is not None]
        cheapest_tok = min(priced, key=lambda m: m["per_m_out"]) if priced else None
        if cheapest_tok and cheapest_tok["id"] != pick and cheapest_tok.get("good_rate") is not None:
            pick_row = next((m for m in models if m["id"] == pick), None)
            cpt = dict(id=cheapest_tok["id"], per_m_out=cheapest_tok["per_m_out"],
                       good_rate=cheapest_tok["good_rate"], per_good=cheapest_tok["per_good"],
                       pick=pick, pick_good_rate=(pick_row or {}).get("good_rate"),
                       pick_per_good=(pick_row or {}).get("per_good"))
    result = dict(scope=(f"intent '{intent}'" if intent else "all intents"), as_of=as_of, labeled=labeled_any,
                  metric=("$/good-result" if labeled_any else "$/M output (quality not labeled yet)"),
                  pick=pick, cheapest_per_token=cpt, models=models,
                  unmeasured_for_intent=unmeasured_catalog_models(intent, (m["id"] for m in models)))
    if intent:
        from ... import route_realized
        result["routing"] = route_realized.routing_summary(intent, as_of=as_of)
    return result


def advise(intent=None, plan=None, as_of=None):
    r = ranked(intent, as_of)
    scope = r["scope"]
    if not r["models"]:
        print(f"no measured historical data for {scope}" + (f" as of {as_of}" if as_of else "") +
              f" — {_EMPTY_MEASURED_RANKING_EXPLANATION}")
        _print_unmeasured_for_intent(r["unmeasured_for_intent"])
        return 0
    rows, labeled_any, metric = r["models"], r["labeled"], r["metric"]

    print(f"spendguard advise — {scope}" + (f"  (as of {as_of})" if as_of else "") + "\n")
    print(f"{'model':<22}{'jobs':>6}{'$ total':>11}{'$/M out':>10}{'good%':>7}{'$/good':>10}")
    for m in rows:
        # `is not None`, NOT truthiness. A computed 0.0 is a real measurement — a call served entirely from
        # cache costs $0 per million output tokens — and rendering it as '—' tells the reader the number
        # could not be computed when in fact it was, and it was the best result in the table.
        print(f"{m['id'][:21]:<22}{m['jobs']:>6}{('$%.2f' % m['cost']):>11}"
              f"{('$%.2f' % m['per_m_out']) if m['per_m_out'] is not None else '—':>10}"
              f"{('%.0f%%' % (100*m['good_rate'])) if m['good_rate'] is not None else '—':>7}"
              f"{('$%.4f' % m['per_good']) if m['per_good'] is not None else '—':>10}")
        if not m["valuation_complete"]:
            print("  unknown usage/value — token-dependent valuation is unavailable")
    best = r["pick"] or rows[0]["id"]
    if r["pick"]:
        print(f"\n→ considering history, prefer: {best}  (lowest {metric})")
    else:
        print(f"\n→ not enough signal to rank by {metric} yet (no model has a measured value); most-used is "
              f"{best}. Run `spendguard reconstruct` for quality labels, then re-check.")
    cpt = r.get("cheapest_per_token")
    if cpt:
        gr = ("%.0f%%" % (100 * cpt["good_rate"])) if cpt["good_rate"] is not None else "—"
        pgr = ("%.0f%%" % (100 * cpt["pick_good_rate"])) if cpt["pick_good_rate"] is not None else "—"
        pg = ("$%.4f/good" % cpt["per_good"]) if cpt["per_good"] is not None else "no good result"
        print(f"  ℹ️ cheapest per token is {cpt['id']}: ${cpt['per_m_out']:.2f}/M out, {gr} good → {pg}. "
              f"The $/good pick {cpt['pick']} ({pgr} good) costs less per GOOD result — low $/token is not low $/answer.")
    plan_key = _resolve_plan(plan, {m["id"]: m for m in rows}) if plan else None
    if plan_key and plan_key != best:
        pr = next(m for m in rows if m["id"] == plan_key)
        br = rows[0]
        plan = plan_key
        # TWO FIXES HERE, and only one of the guards is a truthiness bug.
        #
        # `pr[4] and br[4]` skipped the comparison whenever EITHER side measured 0.0 — including the case
        # worth printing most loudly, a plan costing real money against a best that costs nothing. The
        # plan side becomes `is not None`.
        #
        # `br[4]` stays truthy on purpose: it is the DIVISOR, and a zero denominator is a mathematical
        # impossibility rather than a missing value. Guarding a divisor is not the same mistake.
        #
        # The denominator itself was also wrong. "N% costlier THAN the best" is measured against the best,
        # so (pr-br)/br. Dividing by pr answered a different question and understated every premium: a plan
        # costing 3x the best reported 67% rather than 200%, and the ceiling was 100% no matter how bad it
        # got — the number could never say "this is 10x".
        if labeled_any and pr["per_good"] is not None and br["per_good"]:
            print(f"  your plan {plan}: {(pr['per_good']-br['per_good'])/br['per_good']*100:.0f}% costlier per good result than {best}.")
        elif pr["per_m_out"] is not None and br["per_m_out"]:
            print(f"  your plan {plan}: {(pr['per_m_out']-br['per_m_out'])/br['per_m_out']*100:.0f}% costlier per output token than {best}.")
    if not labeled_any:
        print("  ⚠️ no quality labels here yet — this ranks COST only. Add judge/feedback or Layer-2 mining for quality.")
    _print_unmeasured_for_intent(r["unmeasured_for_intent"])
    print(f"  ⚠️ {sum(m['jobs'] for m in rows)} jobs; confounds possible — confirm head-to-head with "
          f"`spendguard compare` on a fixed sample. (history proposes, compare disposes.)")
    try:                        # learned-calibration confidence (fill ratios etc.) — see `spendguard calibrate`
        from ... import calibrate as _cal
        for ln in _cal.calibration_summary_lines():
            print("  " + ln)
    except Exception:
        pass
    return 0


def _print_unmeasured_for_intent(gaps):
    if not gaps:
        return
    print(f"\n{_EVIDENCE_GAP_SECTION_LABEL}")
    for gap in gaps:
        print(f"  - {gap['id']}: {gap['note']} Remedy: `{gap['remedy']}`")


def main(argv=None):
    ap = argparse.ArgumentParser()
    add_registered_cli_argument(ap, 'advise/advise.main/ap/--intent')
    add_registered_cli_argument(ap, 'advise/advise.main/ap/--plan')
    add_registered_cli_argument(ap, 'advise/advise.main/ap/--as-of')
    a = ap.parse_args(argv)
    return advise(intent=a.intent, plan=a.plan, as_of=a.as_of)
