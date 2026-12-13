"""Receipt display components for reconciliation provenance and guarded savings."""

from .receipt_tally import _money, _windows


def _receipt_reconciliation_line(t: dict) -> str:
    """Describe the separate monthly reconciliation without changing the API headline."""
    split = (t.get("api_provenance") or {}).get("month") or {}
    if not split.get("reconciliation_count"):
        return ""
    line = (f"API provenance (mo): gate-recorded {_money(split['gate_recorded'])}"
            f" + reconciled from provider {_money(split['reconciled_provider'])}"
            f" - over-attribution {_money(split['over_attribution'])}"
            f" = {_money(split['api_total'])} combined")
    if "unattributed_reconciled" in split:
        line += f"; unattributed reconciliation {_money(split['unattributed_reconciled'])} (all repos)"
        if split.get("unattributed_over_attribution"):
            line += f", over-attribution {_money(split['unattributed_over_attribution'])}"
    return line


def _receipt_reconciliation_lines(t: dict) -> list:
    line = _receipt_reconciliation_line(t)
    return [line] if line else []


def _receipt_prompt_cache_savings(s: dict) -> list:
    amount = (s.get("by_source") or {}).get("prompt_cache")
    return ([f"     └ prompt-cache (system read at the cache discount)   {_money(amount)}"] if amount else [])


def _receipt_guarded_savings_lines(t: dict, guard) -> list:
    """The THIRD axis — GUARDED SAVINGS (avoided $), shown SEPARATELY and NEVER added into Actual $ or Est value $.
    Measured sources (cache·block·cascade·realized) and counterfactual ones (advisor·compaction) are kept apart so a
    counterfactual is never blurred into a measured number, and a sanity ratio vs the (real + est-value) baseline
    FLAGS a vanity figure rather than hiding it. Empty when nothing has been guarded yet."""
    try:
        month = _windows()[2]
        s = guard.saved_since(month)
    except Exception:
        return []
    if not s or (s.get("total") or 0) <= 0:
        return []
    ev = (t.get("est_value") or {}).get("month") or 0
    baseline = (t.get("real_month") or ((t.get("api") or {}).get("month") or 0)) + ev
    try:
        cx = guard.savings_crosscheck(baseline, since=month)
    except Exception:
        cx = {}
    out = ["guarded savings this month (avoided $ — a 3rd axis, NEVER added to Actual or Est value):"]
    if s.get("certain"):
        out.append(f"   measured (cache·prompt-cache·block·cascade·realized)   {_money(s['certain'])}")
        out += _receipt_prompt_cache_savings(s)
    if s.get("counterfactual"):
        out.append(f"   counterfactual (advisor·compaction)       {_money(s['counterfactual'])}  (estimated)")
    # ratio vs the (real + est-value) baseline is shown as a FACT, not judged by a threshold — the reader decides
    # whether a big number is legitimate (a blocked batch can dwarf a low month). The number is auditable by source.
    tail = f"   [{cx['ratio']}× the {_money(cx['baseline'])} baseline]" if cx.get("ratio") is not None else ""
    out.append(f"   Σ saved ~{_money(s['total'])}{tail}")
    return out
