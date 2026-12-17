"""Plan VALUE of every subscription lane, priced uniformly from the calls ledger.

WHY THIS EXISTS. The claude-code and codex lanes get their est-value from session-log miners (`spendguard cc`,
`spendguard codex`): those CLIs write transcripts we mine, capturing ALL plan usage, not just spendguard's own
prompts. The gemini (Antigravity `agy`) and zai (GLM Coding) lanes have no such transcript source — so when the
advisor delegates to them, the call is recorded ($0 billed, kind='subscription', executor=<lane>) but its plan
VALUE was invisible: $0 on the est-value axis, which also blinded the load-balancer's utilization brain to them.

WHAT IT DOES. Every subscription call already carries its token counts and its lane in the `calls` ledger. This
module prices those tokens at API-equivalent rates (`pricing.realtime_cost`) and stamps a dedicated routed-value
cache for the receipt's per-lane view. It does not write the session miners' broader transcript-value cache.

WHICH LANES. Every executor in `_execution_accessors.resolve__LANES()`, DERIVED from the lane registry. Session-mined transcript value is a
separate concept and is neither compared with nor merged into this routed ledger value.

HONEST SCOPE. This values the calls spendguard DELEGATED through the lane (the ones in our ledger) — not other,
non-spendguard usage of that CLI, for which we have no log source. It is the value of the work spendguard sent,
priced at what the metered API would have charged; $0 billed, because a flat-fee plan served it.
"""
from __future__ import annotations

from spendguard.generate.execution import execution_accessors as _execution_accessors

from ...capability_cli_parsing import registered_cli_option_token

import datetime as _dt
import json
import time

from ... import config

_WINDOW_DAYS = 40           # retain per-day detail long enough to re-bucket a current-month view
_REFRESH_MAX_AGE_S = 180    # the receipt path calls refresh_lane_value_if_stale(); only re-price when older than this

# The SERVER CHANNEL a lane executor's est-value pushes under. Identity for most; the ONE quirk is the zai-coding
# LANE, which the server/client ledger contract names 'zai' (server core.ts CHANNELS). Derived-with-one-override,
# never a hardcoded per-lane table (the no-hardcoding rule).
_LANE_CHANNEL = {"zai-coding": "zai"}


def _channel_for(executor: str) -> str:
    return _LANE_CHANNEL.get(executor, executor)


def ledger_valued_lanes() -> set:
    """Every active subscription-lane executor, derived from the routing registry."""
    return {name for name, _mod in _execution_accessors.resolve__LANES().values()}


def _subscription_rows(since: str, valued: set):
    """Stream subscription calls on valued lanes since the requested date."""
    if not valued:
        return
    from spendguard.store.spend_search.ledger_read_accessors import resolve_stream_lane_subscription_calls as read_lane_subscription_calls
    yield from (row.values for row in read_lane_subscription_calls(since, valued))


def _stamp_month_value(record, month_start):
    """Return this month's lane value, or None when any activity is unpriced."""
    if any(day >= month_start and n for day, n in record["unpriced_by_day"].items()):
        return None
    return sum(usd for day, usd in record["by_day"].items() if day >= month_start)


def stamp_from_ledger(window_days: int = _WINDOW_DAYS) -> dict:
    """Price active lanes' subscription calls at API rates and replace the routed-value cache.

    Returns {executor: month_value_usd}, with None when a lane has current-month activity containing an unpriceable
    call. This store is deliberately separate from the miners' transcript-value cache. Best-effort; never raises.

    Within one stamp, each (use-name, lane) pair uses the card that first priced a row successfully.
    Later price, alias, or date changes do not change that card during the stamp. An unsuccessful resolution
    or cost is retried on the next row. Replaced dispatch links take effect on the next row.
    """
    from spendguard.store.spend_search.ledger_read_contracts import LedgerSettlementIncomplete
    out = {}
    try:
        from ..spend_reporting import spend_reporting_accessors
        valued = ledger_valued_lanes()
        if not valued:
            return out
        since = (spend_reporting_accessors.resolve__utc_today() - _dt.timedelta(days=window_days)).strftime("%Y-%m-%d")
        by_lane = {}
        from ...store.reference_data import reference_data_accessors
        cards = {}
        for ex, ts, prov, model, in_tok, out_tok, project in _subscription_rows(since, valued):
            day = (ts or "")[:10]
            try:
                val = reference_data_accessors.resolve_price_lane_stamp_row(cards, model, ex, in_tok, out_tok)
            except Exception:
                val = None
            rec = by_lane.setdefault(ex, {"by_day": {}, "activity_by_day": {}, "unpriced_by_day": {}})
            rec["activity_by_day"][day] = rec["activity_by_day"].get(day, 0) + 1
            if val is None:
                rec["unpriced_by_day"][day] = rec["unpriced_by_day"].get(day, 0) + 1
            else:
                rec["by_day"][day] = rec["by_day"].get(day, 0.0) + val
        month_start = spend_reporting_accessors.resolve__windows()[2]
        for ex, rec in by_lane.items():
            rec["asof"] = spend_reporting_accessors.resolve__windows()[0]
            if not any(day >= month_start and n for day, n in rec["activity_by_day"].items()):
                continue
            out[ex] = _stamp_month_value(rec, month_start)
        p = spend_reporting_accessors.resolve__receipt_aggregate_cache_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        config.update_json(p, lambda d: d.update({"routed_lane_value": by_lane}), reason="lane-value",
                           first_line_key="render_snapshot")
        return out                                        # SUCCESS (out may be {} = no valued lanes / no rows)
    except LedgerSettlementIncomplete:
        raise
    except Exception:
        return None                                       # ERROR — a distinct signal so refresh_lane_value_if_stale
        #                                                   does NOT reset the freshness timer on a failed stamp


def _mark_stamped() -> None:
    """Record WHEN the ledger lanes were last priced, so refresh_lane_value_if_stale can cheap-skip until stale."""
    try:
        from ..spend_reporting import spend_reporting_accessors
        p = spend_reporting_accessors.resolve__receipt_aggregate_cache_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        # This as-of stamp is persisted.
        config.update_json(p, lambda d: d.__setitem__("lane_value_asof", time.time()) or d, reason="lane-value",
                           first_line_key="render_snapshot")
    except Exception:
        pass


def refresh_lane_value_if_stale(max_age_s: int = _REFRESH_MAX_AGE_S) -> None:
    """Re-price registered lanes when stale or when cached lane values are absent. Called from the every-turn
    receipt path; fresh, populated caches stay on the single-read fast path. Best-effort."""
    try:
        from ..spend_reporting import spend_reporting_accessors
        p = spend_reporting_accessors.resolve__receipt_aggregate_cache_path()
        last = 0
        lane_values = None
        if p.exists():
            try:
                cache = json.loads(p.read_text())
                last = cache.get("lane_value_asof") or 0
                lane_values = cache.get("routed_lane_value")
            except Exception:
                last = 0
                lane_values = None
        # This measures the age of a stamp persisted by another process.
        if (time.time() - float(last or 0)) < max_age_s and lane_values:
            return
    except Exception:
        return
    if stamp_from_ledger() is not None:               # mark fresh ONLY when the stamp SUCCEEDED (even if it found no
        _mark_stamped()                                # rows); an ERROR (None) must retry next tick, not sleep max_age_s


def day_totals(member_ref, window_days: int = _WINDOW_DAYS):
    """The SERVER-PUSH twin of stamp_from_ledger (which stamps the LOCAL receipt): the ledger-valued lanes' plan
    VALUE as /v1/ledger est-value rows (billed=False, channel=<lane>), aggregated per (project, day, provider, model,
    lane). Same pricing, shaped for the org dashboard so gemini/zai plan usage is visible THERE, not just locally —
    the client half of the server's EST_VALUE_CHANNELS. [] on no rows/error. day_totals is the est-value-source
    PROTOCOL (chat/claudecode implement it too), dispatched by each source's own sync."""
    from ..spend_reporting import spend_reporting_accessors
    from ...store.reference_data import reference_data_accessors
    valued = ledger_valued_lanes()
    if not valued:
        return []
    since = (spend_reporting_accessors.resolve__utc_today() - _dt.timedelta(days=window_days)).strftime("%Y-%m-%d")
    agg, skipped_no_day = {}, 0
    for ex, ts, prov, model, in_tok, out_tok, project in _subscription_rows(since, valued):
        day = (ts or "")[:10]
        if not day:
            skipped_no_day += 1                           # can't attribute to a day → COUNT it, never drop silently
            continue
        try:
            val = (None if in_tok is None or out_tok is None else
                   reference_data_accessors.resolve_use_name_cost(model, int(in_tok), int(out_tok), lane=ex))
        except Exception:
            val = None
        key = (project or "", day, prov or "?", model or "?", ex)
        e = agg.setdefault(key, {"value": 0.0, "calls": 0, "in_tok": 0, "out_tok": 0})
        e["value"] = None if e["value"] is None or val is None else e["value"] + val
        e["calls"] += 1
        for field, count in (("in_tok", in_tok), ("out_tok", out_tok)):
            e[field] = None if e[field] is None or count is None else e[field] + int(count)
    if skipped_no_day:
        config.warn_once(f"[lane_value] {skipped_no_day} lane subscription row(s) had no timestamp — excluded from the "
                         f"push (their plan value is a lower bound by that much until the rows carry a day).")
    return [{"day": day, "provider": prov, "model": model, "kind": "workload", "channel": _channel_for(ex),
             "billed": False, "spend_micros": None if e["value"] is None else round(e["value"] * 1_000_000),
             "calls": e["calls"], "value_complete": e["value"] is not None,
             "token_usage_complete": e["in_tok"] is not None and e["out_tok"] is not None,
             "in_tokens": e["in_tok"], "out_tokens": e["out_tok"], "member_ref": member_ref, "project": project}
            for (project, day, prov, model, ex), e in agg.items()]


def sync(dry=False):
    """Push the registered lanes' ledger-derived plan VALUE (billed=False, channel=<lane>) to the server, so the org
    dashboard's work-done / unit-economics count them (the client twin of the server's EST_VALUE_CHANNELS). Filters to
    THIS connection's owned projects (no cross-attribution); declares a per-channel replace so re-syncs never stack.
    Runs inside `saas sync` (hourly via launchd). Best-effort; never raises out."""
    from ...egress import saas_accessors
    c = saas_accessors.resolve_saas_connection()
    if c.get("visibility", "private") == "private":
        return {"skipped": "visibility=private"}
    cok, cwhy = saas_accessors.resolve_contributor_ok()
    if not cok:
        return {"skipped": cwhy}
    stamp_from_ledger()                                   # keep the LOCAL receipt stamp fresh too (best-effort)
    rows = day_totals(saas_accessors.resolve_contributor())
    flt = saas_accessors.resolve__project_filter(c)       # only this connection's projects (same guard as build_rollup_rows)
    if flt is not None:
        rows = [r for r in rows if (r.get("project") or "").lower() in flt]
    for r in rows:
        r["uid"] = saas_accessors.resolve__row_uid(r)
    if dry:
        return {"day_totals": rows}
    if any(not row["value_complete"] or not row["token_usage_complete"] for row in rows):
        # The server wire contract accepts measured integer amounts only. Preserve the
        # unknown locally and explicitly refuse this push rather than encode it as zero.
        return {"skipped": "unknown usage/value in lane ledger; server push requires complete telemetry"}
    if not rows:
        return {"skipped": "no ledger-valued lane value for this connection"}
    channels = sorted({r["channel"] for r in rows})      # replace per (channel, billed=False) so re-syncs don't stack
    try:
        return saas_accessors.resolve__request("POST", "/v1/ledger", {"visibility": c.get("visibility"), "day_totals": rows,
                             "replace": [{"channel": ch, "billed": False} for ch in channels]})
    except RuntimeError as e:
        if " 404" in str(e) or " 405" in str(e):
            return {"skipped": "server has no /v1/ledger endpoint yet"}
        raise


def main(argv=None) -> int:
    """`spendguard lanevalue` — force a re-price of the ledger-valued lanes and print each lane's plan value. This is
    the refresh command the stale-receipt caption points at for these lanes (mirrors `spendguard codex`).
    `--sync` pushes the plan value to the server (billed=false, channel=<lane>); `--sync --dry` shows what would go."""
    argv = list(argv or [])
    if registered_cli_option_token('lanevalue/--sync') in argv:
        r = sync(dry=registered_cli_option_token('lanevalue/--dry') in argv)
        if r.get("skipped"):
            print(f"lanevalue --sync skipped: {r['skipped']}")
        elif "day_totals" in r:                           # --dry: the rows, not pushed
            rows = r["day_totals"]
            chans = sorted({x["channel"] for x in rows})
            print(f"lanevalue --sync --dry: {len(rows)} est-value row(s) → channels {chans or '—'} (billed=false, NOT pushed)")
        else:
            print(f"lanevalue --sync: pushed lane plan value (billed=false) → {r}")
        return 0
    stamped = stamp_from_ledger()
    if stamped is not None:                            # only reset freshness on success; None = error (don't mask it)
        _mark_stamped()
    stamped = stamped or {}
    valued = sorted(ledger_valued_lanes())
    print("Registered subscription lanes — plan VALUE priced from the calls ledger:")
    if not valued:
        print("  (no such lanes configured)")
        return 0
    for ln in valued:
        v = stamped.get(ln)
        if ln not in stamped:
            print(f"  {ln:<16} —        (no subscription calls in the last {_WINDOW_DAYS}d)")
        elif v is None:
            print(f"  {ln:<16} unknown usage/value  (in-window activity includes incomplete telemetry or an unpriceable model)")
        else:
            print(f"  {ln:<16} ${v:,.2f}  (routed ledger value; window {_WINDOW_DAYS}d)")
    print("  ⚠ USAGE VALUE (tokens × API pricing), NOT $ billed — a flat-fee plan served these. Shown on the")
    print("    est-value axis of `spendguard receipt`, never added into real spend.")
    return 0


if __name__ == "__main__":      # python -m spendguard.lane_value
    raise SystemExit(main())
