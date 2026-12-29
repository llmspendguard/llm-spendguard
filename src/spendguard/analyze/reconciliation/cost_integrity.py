"""Cross-check metered costs using disjoint input/output/cache-read/cache-write axes.

Split rows use catalog rates and pricing's five-minute cache-write convention. Legacy rows lack
cache evidence: retain the old ceiling as best effort, but report a named coverage gap.
"""
import logging
import math
import traceback

from ...store.reference_data import pricing_accessors
from ...store.spend_search import ledger_read_accessors

COST_INTEGRITY_LOGGER = logging.getLogger(__name__)
COST_INTEGRITY_LEGACY_WIDTH = 7

_CEIL_EPS = 1e-6     # relative float-rounding tolerance comparing cost to the ceiling — NOT a 'suspicious' band


def _max_token_cost(model, in_tok, out_tok, batch):
    """The MAXIMUM cost the pricing model can assign to these tokens: every input token billed as a cache WRITE at
    the largest documented cache-write rate for the model, with output at list. No honest
    call can cost more, so a recorded cost above this is a provable token UNDER-RECORDING — not a judgement. None
    when the model is unpriced (the bound is unknowable). Decomposed via the public cost fns (input-only + output-
    only) so it tracks their real rates for realtime vs batch without re-deriving the per-model price table."""
    if in_tok is None or out_tok is None:
        return None
    try:
        card = pricing_accessors.priced_model_rates(model)
        tokens = int(in_tok)
        candidates = [pricing_accessors.priced_card_token_cost(card, tokens, int(out_tok), 0, batch,
                                                                model=model)]
        for duration in ("5m", "1h", "12h"):
            kwargs = {"cache_creation_tok" if duration == "5m" else
                      f"cache_creation_{duration}_tok": tokens}
            try:
                candidates.append(pricing_accessors.priced_card_token_cost(
                    card, 0, int(out_tok), 0, batch, model=model, **kwargs))
            except (ValueError, pricing_accessors.price_unknown_error_type()):
                continue
    except pricing_accessors.price_unknown_error_type():
        return None
    return max(candidates)


def _reconstruct_split_token_cost(model, in_tok, out_tok, cache_read_tok, cache_write_tok, batch,
                                  *, charge_date=None, recorded_rates=None):
    """Price disjoint token axes without the pricing cost helper's missing-cache-rate fallback.

    in_tok here is fresh input (as in spend_events), whereas pricing's public helpers include reads in input.
    Cache creation uses the same five-minute multiplier as the pricing cost helper; one-hour evidence needs its own axis.
    """
    counts = (in_tok, out_tok, cache_read_tok, cache_write_tok)
    if any(value is None or not math.isfinite(float(value)) or float(value) < 0 for value in counts):
        raise ValueError(f"Incomplete or invalid token axes: {counts!r}")
    rates = pricing_accessors.priced_model_rates(model, as_of=charge_date) if recorded_rates is None else recorded_rates
    read_key = "batch_cached_in" if batch else "cached_in"
    if cache_read_tok:
        rates[read_key]
    if cache_write_tok and rates.get("cache_write") is None and rates.get("provider") != "anthropic":
        raise ValueError(f"No authoritative cache-write rate for {model!r}: {rates!r}")
    cost = pricing_accessors.priced_card_token_cost(
        rates, in_tok + cache_read_tok, out_tok, cache_read_tok, batch, cache_write_tok, model=model)
    if not math.isfinite(cost) or cost < 0:
        raise ValueError(f"Invalid priced token cost: {cost!r}")
    return cost


def _recorded_token_rates_from_axes(kind, stamped_axes):
    """Return complete stamped rates in the shape consumed by pricing reconstruction."""
    if len(stamped_axes) != 4 or any(rate is None for rate in stamped_axes):
        return None
    recorded_rates = dict(zip(("in_", "out", "cached_in", "cache_write"), stamped_axes))
    if kind == "batch":
        recorded_rates.update(batch_in=stamped_axes[0], batch_out=stamped_axes[1],
                              batch_cached_in=stamped_axes[2])
    return recorded_rates


def classify_impossible_cost_buckets(rows, *, gaps=None):
    """Return mismatches and uncheckable count; optionally collect named coverage gaps.

    Seven-column rows are legacy ceiling-only evidence. Nine-column rows append disjoint cache read/write counts.
    Numeric comparison is accounting arithmetic, not a semantic judgement.
    """
    findings, unpriced = [], 0
    for row in rows:
        model, day, kind, n, ledger_cost, in_tok, out_tok, *extra_axes = row
        cache_axes = extra_axes[:2]
        stamped_axes = extra_axes[2:6]
        split = len(cache_axes) == 2 and all(axis is not None for axis in cache_axes)
        identity = {"model": model, "day": day, "kind": kind, "n": int(n)}
        if not split and gaps is not None:
            gaps.append({**identity, "gap": "legacy_cache_split_missing", "basis": "best-effort ceiling only"})
        try:
            recorded_rates = _recorded_token_rates_from_axes(kind, stamped_axes)
            expected = (_reconstruct_split_token_cost(model, in_tok, out_tok, *cache_axes, kind == "batch",
                                                      charge_date=day, recorded_rates=recorded_rates)
                        if split else _max_token_cost(model, in_tok, out_tok, kind == "batch"))
            if expected is None:
                unpriced += 1
                if gaps is not None:
                    gaps.append({**identity, "gap": "token_cost_reconstruction_unavailable",
                                 "error": f"pricing returned no token cost for {model!r}"})
                continue
            lc = float(ledger_cost)
            if not math.isfinite(lc) or lc < 0:
                raise ValueError(f"Invalid ledger cost: {ledger_cost!r}")
        except pricing_accessors.price_unknown_error_type() as exc:
            # Missing catalog data is incomplete coverage, retained as a named gap.
            unpriced += 1
            if gaps is not None:
                gaps.append({**identity, "gap": "token_cost_reconstruction_unavailable",
                             "error": repr(exc)})
            continue
        except Exception as exc:
            COST_INTEGRITY_LOGGER.exception("Cost integrity reconstruction failed for %r", identity)
            unpriced += 1
            if gaps is not None:
                gaps.append({**identity, "gap": "token_cost_reconstruction_unavailable",
                             "error": f"{exc!r}\n{traceback.format_exc()}"})
            continue
        mismatch = (not math.isclose(lc, expected, rel_tol=_CEIL_EPS) if split
                    else lc > expected * (1.0 + _CEIL_EPS))
        if mismatch:
            findings.append({**identity, "ledger_cost": lc, "ceiling": expected,
                             "expected_cost": expected, "basis": "split" if split else "legacy ceiling",
                             "ratio": lc / expected if expected else None})
    findings.sort(key=lambda f: -(f["ratio"] if f["ratio"] is not None else float("inf")))
    return findings, unpriced


def audit_metered_cost_vs_tokens(since_days=7):
    """Read the ledger and run classify_impossible_cost_buckets over metered PRICED rows (kind in realtime/batch,
    cost recorded, not suspect). Returns {ok, findings, unpriced, checked[, error]}. ok=False means the LEDGER READ
    ITSELF FAILED — a distinct, honest UNKNOWN that callers must NOT render as clean (a missing column or locked db
    is not 'no findings'). Read-only; own short-lived connection."""
    try:
        rows = ledger_read_accessors.read_metered_cost_buckets(since_days)
    except ledger_read_accessors.ledger_read_schema_error_type() as e:
        return {"ok": False, "error": str(e), "findings": [], "unpriced": 0, "checked": 0}
    except Exception as e:
        COST_INTEGRITY_LOGGER.exception("Cost integrity ledger read failed")
        return {"ok": False, "error": f"{e!r}\n{traceback.format_exc()}", "findings": [], "unpriced": 0, "checked": 0}
    gaps = []
    findings, unpriced = classify_impossible_cost_buckets((row.values for row in rows), gaps=gaps)
    return {"ok": True, "findings": findings, "unpriced": unpriced, "checked": len(rows), "gaps": gaps}


def cost_integrity_lines(since_days=7):
    """doctor/receipt lines for the cost×token cross-check. A ledger READ FAILURE is UNKNOWN (never green). Each
    flagged bucket is a loud, PROVABLE under-recording line. A clean result states its COVERAGE (buckets checked /
    unpriced) so 'cannot tell' is never shown as 'clean'. PURE except for the read inside audit_metered_cost_vs_tokens."""
    r = audit_metered_cost_vs_tokens(since_days=since_days)
    if not r.get("ok"):
        return ["⚪ UNKNOWN — could NOT read the ledger to cross-check cost vs tokens (%s). Not the same as clean."
                % (r.get("error") or "read failed")]
    lines = []
    for f in r["findings"]:
        if f.get("basis") == "split":
            lines.append(f"🔴 cost≠split-token-price: {f['model']} {f['day']} ({f['kind']}, n={f['n']}) "
                         f"recorded ${f['ledger_cost']:.4f}, reconstructed ${f['expected_cost']:.4f} "
                         "from input + output + cache_read + cache_write catalog rates. Investigate.")
        elif f.get("basis") == "legacy ceiling":
            lines.append(f"⚪ UNKNOWN — legacy ceiling exceeded: {f['model']} {f['day']} ({f['kind']}, n={f['n']}); "
                         "cache split missing, so this best-effort bound cannot verify the recorded cost.")
        elif f["ratio"] is None:
            lines.append(f"🔴 cost>max-token-price: {f['model']} {f['day']} ({f['kind']}, n={f['n']}) billed "
                         f"${f['ledger_cost']:.4f} on ~zero priceable recorded tokens — the cost and token columns "
                         f"disagree: tokens UNDER-RECORDED, or a missing/stale price. Investigate.")
        else:
            lines.append(f"🔴 cost>max-token-price: {f['model']} {f['day']} ({f['kind']}, n={f['n']}) billed "
                         f"${f['ledger_cost']:.4f} = {f['ratio']:.2f}x the MAX the price table can assign to its "
                         f"recorded tokens (every input token as a 1h cache-write + output at list; ceiling "
                         f"${f['ceiling']:.4f}) — above what any caching permits, so the ledger's own cost and token "
                         f"columns disagree: tokens UNDER-RECORDED, or a STALE price for this model. Investigate.")
    if r.get("gaps"):
        lines.extend(f"⚪ UNKNOWN — {gap['gap']}: {gap['model']} {gap['day']} ({gap['kind']}, n={gap['n']}) "
                     + gap.get("error", gap.get("basis", "")) for gap in r["gaps"])
    if not lines:
        cov = f"{r['checked']} metered bucket(s) checked"
        if r["unpriced"]:
            cov += f", {r['unpriced']} unpriced (not checkable — no price)"
        lines.append(f"🟢 no metered cost mismatch (split reconstruction or legacy ceiling) — {cov} (last {since_days}d)")
    elif r["unpriced"]:
        lines.append(f"ℹ {r['unpriced']} uncheckable metered bucket(s): token-cost reconstruction unavailable (see named gaps)")
    return lines
