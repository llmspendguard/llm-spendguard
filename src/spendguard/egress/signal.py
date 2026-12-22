"""Efficiency SIGNAL — the scrubbed, server-bound roll-up that turns the local corpus into "which work is worth
the spend." Per (project · intent · model): cost (from batch billing) + quality (good-rate from judging) + waste
(cost on bad outputs) + a short context label + a recommendation. NO raw prompts leave — only the signal.

Build: `spendguard signal` (preview) / `spendguard signal push` (→ /v1/signal, this repo's project, via its key).
"""

from ..capability_cli_parsing import registered_cli_option_token
import datetime


def build_signals(since=None):
    """Per (project, intent, model) signal rows from the recovered call corpus + batch costs + quality."""
    from .. import config, backfill, conv
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
    from spendguard.store.spend_search.ledger_read_accessors import resolve_normalize_ledger_time_bound as normalize_ledger_time_bound, resolve_bind_ledger_time_bound as bind_ledger_time_bound
    since = bind_ledger_time_bound(normalize_ledger_time_bound(since if since not in (None, "") else config.month_start_utc(), "since", ">="))
    bcost = {}
    for _prov, model, cost, _it, _ot, day, bid in (backfill._openai_rows() + backfill._anthropic_rows()):
        if (day or "") >= since:
            bcost[bid] = bcost.get(bid, 0.0) + (cost or 0.0)   # unpriced (None) contributes nothing, never a TypeError
    with config.ledger_op('callio', _call_corpus_accessors.resolve__ensure_callio_schema) as db:
        # THE SAME WINDOW ON BOTH SIDES. `since` gated the billing rows above but not this aggregate, so call
        # counts and quality ratios were computed over the ENTIRE corpus while the costs beside them covered one
        # month. Every derived $/call was that month's spend divided by all-time calls — too low, by however
        # much history the store had accumulated, and getting worse the longer the tool ran.
        rows = db.execute("SELECT COALESCE(NULLIF(intent,''),''), model, batch, COUNT(*), "
                          "SUM(quality IS NOT NULL), SUM(quality='good'), "
                          "CASE WHEN COUNT(in_tok)=COUNT(*) THEN SUM(in_tok) END, "
                          "CASE WHEN COUNT(out_tok)=COUNT(*) THEN SUM(out_tok) END "
                          "FROM call_io WHERE COALESCE(ts,'') >= ? GROUP BY intent, model, batch",
                          (since,)).fetchall()
    bmap = conv.batch_project_map()           # AGENTIC: batch → its subconversation's classified project
    agg = {}
    for intent, model, batch, n, judged, good, itok, otok in rows:
        proj = (bmap.get(batch, {}).get("project") or "").lower()   # per-batch agentic attribution (no regex)
        key = (proj, intent, model)
        a = agg.setdefault(key, dict(project=proj, intent=intent, model=model, calls=0, cost=0.0,
                                     judged=0, good=0, tin=0, tout=0, batches=set()))
        a["calls"] += n; a["judged"] += (judged or 0); a["good"] += (good or 0)
        a["tin"] = None if a["tin"] is None or itok is None else a["tin"] + itok
        a["tout"] = None if a["tout"] is None or otok is None else a["tout"] + otok
        a["batches"].add(batch)
    # cost is per BATCH (full billed), counted once per (intent,model) group that owns the batch. EXCLUDE cancelled
    # batches: cancellation_rows() surfaces their spend separately, so counting them in the live aggregate too would
    # DOUBLE-count cancelled $ (it appears in call_io AND as a cancelled-waste row). Compute once, reuse below.
    cancelled = _cancelled_billed(bmap)
    for a in agg.values():
        a["cost"] = round(sum(bcost.get(b, 0.0) for b in a["batches"] if b not in cancelled), 6)

    def recommend(a, gr):
        if gr is not None and gr < 0.7:
            return f"low good-rate ({gr:.0%}) — review the prompt/model for this intent before scaling"
        if "opus" in (a["model"] or "").lower() and a["cost"] > 20:
            return "opus-heavy spend — A/B a cheaper model (spendguard experiment) on a fixed sample"
        if a["tin"] is not None and a["tin"] > 0 and a["calls"] and (a["tin"] / a["calls"]) < 40:
            return "tiny prompts — pack more per request (under-batching wastes flagship calls)"
        return ""

    day = datetime.date.today().isoformat()
    out = []
    for a in agg.values():
        gr = (a["good"] / a["judged"]) if a["judged"] else None
        out.append(dict(
            project=a["project"], intent=a["intent"], model=a["model"], day=day,
            calls=a["calls"], cost_micros=round(a["cost"] * 1_000_000),
            judged=a["judged"], good_rate=gr,
            waste_micros=round(a["cost"] * (1 - gr) * 1_000_000) if gr is not None else 0,
            tokens_in=a["tin"], tokens_out=a["tout"],
            token_usage_complete=a["tin"] is not None and a["tout"] is not None,
            context=(a["intent"] or "(none)")[:120], recommendation=recommend(a, gr),
        ))
    out += cancellation_rows(cancelled)       # cancelled-but-billed = loss; the ONLY place cancelled $ is counted
    return out


def _cancelled_billed(bmap=None):
    """Cancelled-but-billed batches → {bid: {model, cost, project}}. The provider still bills the requests that
    COMPLETED before a cancel (the protocol's cautionary case), so this spend is real. AGENTIC project attribution.
    Shared by build_signals() — which EXCLUDES these bids from the live aggregate so they're not double-counted — and
    cancellation_rows(), which surfaces them as waste. OpenAI GET (free); returns {} if unreachable."""
    from .. import conv, pricing
    try:
        from ..reconcile_openai import load_key, fetch_batches
        batches = list(fetch_batches(load_key()))
    except Exception:
        return {}
    if bmap is None:
        bmap = conv.batch_project_map()       # AGENTIC: cancelled batch → its subconversation's classified project
    out = {}
    for b in batches:
        if b.get("status") != "cancelled":
            continue
        u = b.get("usage") or {}
        it, ot = u.get("input_tokens", 0), u.get("output_tokens", 0)
        if not (it or ot):
            continue                                            # nothing completed → genuinely $0
        # cost_or_unpriced, not batch_cost: this loop is OUTSIDE the fetch try/except, so an unpriced model (or a
        # missing 'model' key) here would propagate and crash build_signals(). Degrade to 0 + record instead.
        cost = pricing.cost_or_unpriced(b.get("model"), it, ot, (u.get("input_tokens_details") or {}).get("cached_tokens", 0))
        proj = (bmap.get(b["id"], {}).get("project") or "") or "unattributed"
        out[b["id"]] = {"model": b.get("model"), "cost": cost, "project": proj}
    return out


def cancellation_rows(cancelled=None):
    """Cancelled-but-billed batches = LOSS — partial work billed then discarded (your protocol: 'never cancel as
    cost control; completed requests still bill'). Surfaced as a signal row per project: full billed cost = waste,
    with the recommendation. `cancelled` may be the precomputed {bid:…} from build_signals() (avoids a re-fetch AND keeps the
    exclude-from-aggregate and the surfaced-waste in lockstep); None → fetch fresh. Free (provider GETs)."""
    import datetime
    if cancelled is None:
        cancelled = _cancelled_billed()
    by_proj = {}
    for info in cancelled.values():
        a = by_proj.setdefault(info["project"], {"cost": 0.0, "n": 0})
        a["cost"] += info["cost"]; a["n"] += 1
    day = datetime.date.today().isoformat()
    return [dict(project=proj, intent="cancelled-batches", model="(various)", day=day,
                 calls=a["n"], cost_micros=round(a["cost"] * 1_000_000), judged=0, good_rate=0.0,
                 waste_micros=round(a["cost"] * 1_000_000), tokens_in=None, tokens_out=None,
                 token_usage_complete=False,
                 context="cancelled mid-run (partial work billed)",
                 recommendation=f"{a['n']} batches cancelled but still billed ${a['cost']:.0f} — completed requests bill; let jobs finish or estimate first, never cancel as cost control")
            for proj, a in by_proj.items()]


def push_signal(dry=False):
    """Push THIS repo's project signal (scrubbed) → /v1/signal via the repo key. Same project filter as the
    ledger roll-up: the connection's own project(s), plus 'unattributed'/'llm-spendguard' (own meta) iff it owns_account
    — so the account-owner also carries the shared no-evidence cancellation loss, and other repos don't double-count."""
    from . import saas_accessors
    c = saas_accessors.resolve_saas_connection()
    flt = saas_accessors.resolve__project_filter(c)
    rows = [r for r in build_signals() if flt is None or (r.get("project") or "") in flt]
    payload = {"signal": rows}
    if dry:
        return payload
    ok, reason = saas_accessors.resolve_ready()
    if not ok:
        return {"skipped": f"not connected: {reason}"}
    if c.get("visibility", "private") == "private":
        return {"skipped": "visibility=private"}
    return saas_accessors.resolve__request("POST", "/v1/signal", payload)


def cmd(argv=None):
    argv = argv or []
    if argv and argv[0] == "push":
        print("signal push:", push_signal(dry=registered_cli_option_token('signal/--dry') in argv))
        return 0
    rows = sorted(build_signals(), key=lambda r: -r["cost_micros"])
    print("efficiency signal (per project · intent · model):")
    print(f"  {'project':12}{'intent':22}{'model':18}{'cost':>10}{'good':>7}{'waste':>9}  recommendation")
    for r in rows[:15]:
        gr = f"{r['good_rate']:.0%}" if r["good_rate"] is not None else "—"
        print(f"  {(r['project'] or '-')[:11]:12}{(r['intent'] or '-')[:21]:22}{r['model'][:17]:18}"
              f"${r['cost_micros']/1e6:>8.2f}{gr:>7}${r['waste_micros']/1e6:>8.2f}  {r['recommendation'][:50]}")
    return 0
