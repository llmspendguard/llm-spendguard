"""When a quoted price and the real bill disagree, SAY SO — loudly, and by judgement rather than by rule.

WHY THIS EXISTS. On 2026-08-12 a sweep was quoted at $22.86–$34.29 and measured at ~$380 — 17x. Every piece
needed to catch that automatically was already here and connected:

    record_estimate()  ->  calibrate.record_prediction()  ->  calibrate.pair()

The estimate was recorded. The actual was captured. `pair()` joined them. And then `report.py` PRINTED the
pair, and nothing else happened. A 17x divergence rendered as a row on a report that nobody was reading at
the moment the money went out. The loop was complete and inert: it observed, and it could not object.

So the missing piece was never measurement. It was CONSEQUENCE.

WHY THE JUDGEMENT IS AGENTIC. The obvious implementation is `if actual > estimate * 1.5: fail`, and that is
exactly the hand-picked cutoff this codebase forbids — it fires on a harmless 1.6x and sleeps through a
1.4x that was pure luck. Whether a divergence means "the estimate was not grounded" depends on things only
reading can settle: was the estimate built from a measured sample or from invented tokens; is the model a
reasoning model whose hidden thinking the estimate never accounted for; did the job scope change after the
quote; is the gap explained by a retry the estimate deliberately excluded. Two reasonable people can
disagree about a given pair, which is the definition of a judgement, so a model makes it.

The code's only jobs are to find every pair, hand each one over, and REFUSE when the judgement says the
estimate was not grounded. Finding and refusing are mechanical. Deciding is not.
"""
from spendguard.generate.execution import execution_accessors as _execution_accessors
import json
import sqlite3
from contextlib import closing
from ...store.money_ledger.ledger_schema_migrations import LEDGER_TIMESTAMP_UTC_MS_COLUMN


class EstimateNotGrounded(Exception):
    """Raised when a recorded estimate diverged from the actual for a reason a reviewer called unsound.

    An exception, not a log line. The whole failure this module addresses is an observation that produced no
    consequence, so the one thing it must not do is add another quiet record."""


JUDGE_SYS = (
    "You review cost estimates against what was actually billed, for a tool whose entire purpose is that a "
    "quoted price can be trusted. You are deciding ONE thing: was the ESTIMATE GROUNDED — built from "
    "measured evidence — or was it asserted from numbers nobody measured?\n\n"
    "A divergence is not automatically a fault. An estimate can be sound and still be wrong: the job scope "
    "changed, a retry fired that the quote deliberately excluded, a provider changed rates. Equally, a "
    "SMALL divergence can come from an ungrounded estimate that got lucky, and that is still a defect — the "
    "next one will not be lucky.\n\n"
    "Judge the METHOD, not the size of the gap. Known ways an estimate becomes ungrounded: token counts "
    "written as literals rather than measured from a sample; ignoring that a reasoning model bills hidden "
    "thinking as output; projecting from a sample taken at different settings than the run; assuming a "
    "cache discount a provider does not give.")

JUDGE_SCHEMA = '{"grounded": true|false, "why": "...", "what_to_fix": "..."}'


def _pairs():
    """Refresh pairing, then read every persisted estimate with captured actuals.

    ``calibrate.pair`` returns operation counts, so its summary is never evidence
    for the grounding judge. The persisted row carries the prediction, measured
    tokens, actual bill, and job context together. Pending predictions and expired
    windows have no captured actual and cannot be judged as estimate/bill pairs.

    Read whole rows so schema additions reach the judge without a second field
    allowlist silently dropping evidence. Pairing commits its updates, so this
    consumer owns a fresh connection without taking ownership of a pooled writer.
    """
    from ... import calibrate, config
    try:
        # pair() refreshes persisted joins and returns COUNTS, not the joined rows.
        calibrate.pair()
        with closing(config.fresh_ledger_conn(calibrate._ensure_cost_predictions_schema)) as connection:
            cursor = connection.execute(
                "SELECT * FROM cost_predictions WHERE paired_ts IS NOT NULL AND actual_calls > 0")
            cursor.row_factory = sqlite3.Row
            rows = list(map(dict, cursor))
            for row in rows:
                row.pop(LEDGER_TIMESTAMP_UTC_MS_COLUMN, None)
            return rows
    except Exception as e:
        raise EstimateNotGrounded(
            f"cannot read estimate/actual pairs ({e}) — a spend guard that cannot check its own quotes "
            f"against the bill is not guarding anything. Fix the pairing before trusting any estimate.")


def adjudicate_grounding(pair, model=None):
    """Was THIS estimate grounded? Agentic — the answer depends on how the number was produced."""
    from ... import config, output_contract
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
    model = model or config.advisor_model()
    body = json.dumps({k: v for k, v in dict(pair).items() if k not in ("prompt", "output")}, default=str)
    with _call_corpus_accessors.resolve_calls_context(intent="spendguard:estimate-divergence"):
        r = _execution_accessors.resolve_call(model,
                          f"An estimate and the actual bill for the same job:\n\n{body}\n\n"   # WHOLE body — a grounding
                          # judge truncated at 2000 chars can lose the fields the verdict turns on; over-window is
                          # refused loudly by _execution_accessors.resolve_call, never clipped.
                          f"Was the estimate GROUNDED in measurement?\nReply JSON only: {JUDGE_SCHEMA}",
                          sig="probe:estimate-divergence", system=JUDGE_SYS, reasoning="minimal")
    if r.get("error") or not r.get("text"):
        # UNJUDGED IS NOT CLEARED. A verdict we could not obtain must not read as approval — that is the
        # same collapse (unverified == clean) this codebase keeps finding elsewhere.
        return {"grounded": None, "why": f"no verdict ({r.get('error') or 'no text'})", "what_to_fix": ""}
    try:
        obj, _ = output_contract._as_obj(r["text"])
    except Exception:
        obj = None
    if not isinstance(obj, dict):
        # A verdict we could not PARSE (non-JSON, or JSON that isn't an object — _as_obj RAISES on the former)
        # is UNJUDGED, not approval. Falling through here rather than crashing keeps the same collapse
        # (cannot-parse == clean) closed that the no-text branch above already guards.
        return {"grounded": None, "why": f"unparseable verdict: {(r.get('text') or '')[:80]!r}", "what_to_fix": ""}
    return {"grounded": obj.get("grounded"), "why": obj.get("why", ""),
            "what_to_fix": obj.get("what_to_fix", "")}


def enforce(raise_on_fail=True, model=None):
    """Judge every recorded estimate against its actual. Returns the verdicts; RAISES on an ungrounded one.

    Call this wherever an estimate authorizes spending, and in CI. `raise_on_fail=False` is for reporting
    surfaces that must render rather than throw — but the default is to raise, because the default failure
    of this whole area has been observing without objecting."""
    out = []
    for p in _pairs():
        v = adjudicate_grounding(p, model=model)
        v["pair"] = p
        out.append(v)
    bad = [v for v in out if v.get("grounded") is False]
    unjudged = [v for v in out if v.get("grounded") is None]
    if raise_on_fail and (bad or unjudged):
        # RAISE on ungrounded OR UNJUDGED: an authorization gate (the raise_on_fail=True caller) that PASSES when
        # no verdict could be obtained is the exact 'unverified == clean' collapse this module warns against — a
        # judge outage would silently authorize spend. (cmd() uses raise_on_fail=False and maps unjudged→exit≠0.)
        lines = "\n".join(f"  - {v.get('why', '')}  FIX: {v.get('what_to_fix', '')}" for v in (bad + unjudged)[:5])
        why = []
        if bad:
            why.append(f"{len(bad)} NOT GROUNDED")
        if unjudged:
            why.append(f"{len(unjudged)} UNJUDGED (no verdict — cannot-tell is not clean)")
        raise EstimateNotGrounded(
            f"{' + '.join(why)} of {len(out)} recorded estimate(s):\n{lines}\n"
            f"An estimate that was not measured — or could not be judged — is a guess with a dollar sign on it. "
            f"Rebuild it from a real sample (spendguard.estimate.fit_from_sample), or fix the judge, before quoting.")
    return {"judged": out, "ungrounded": bad, "unjudged": unjudged}


def cmd(argv=None):
    """`spendguard estimate-divergence` — judge every recorded quote against the bill."""
    try:
        res = enforce(raise_on_fail=False)
    except EstimateNotGrounded as e:
        print(f"REFUSED: {e}")
        return 1
    n = len(res["judged"])
    print(f"{n} estimate/actual pair(s) judged · {len(res['ungrounded'])} NOT GROUNDED · "
          f"{len(res['unjudged'])} UNJUDGED (no verdict — not the same as clean)")
    for v in res["ungrounded"]:
        print(f"  NOT GROUNDED: {v['why']}\n     fix: {v['what_to_fix']}")
    # 'unjudged' means we could NOT get a verdict (adapter error, empty text, non-boolean) — which is NOT the
    # same as clean. Exit non-zero on ungrounded OR unjudged, so a run where the judge failed on everything never
    # reads as a green pass (cannot-tell != clean, per the review-axes doctrine).
    return 1 if (res["ungrounded"] or res["unjudged"]) else 0
