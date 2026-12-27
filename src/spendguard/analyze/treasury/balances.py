"""Per-vendor METERED prepay/credit balance — "how much is available", so routing can prefer idle sunk credit.

Two kinds of metered credit, and the difference is the whole point:
  • SUNK POOL   — manual prepay, no auto-refill (measured: deepseek, moonshot). The money is ALREADY spent;
                  idle or expiring pool is pure loss, so it is worth DRAWING DOWN with substitutable work.
  • ON-DEMAND   — auto-top-up / pay-as-you-go. Every dollar is FRESH money when charged, so there is no
                  "use it before it expires" incentive; a low balance here means an imminent recharge.
Auto-top-up is not exposed by the balance APIs (it lives behind a billing-session key), so which vendors are
on-demand is USER-DECLARED (config balances.pools[vendor].auto_topup) — never guessed.

DISCOVERY, not hardcoding: the available number comes from each vendor's own balance endpoint (config
balances.endpoints; measured defaults for the vendors that expose one), and WHICH field is the spendable
balance is an AGENTIC read (deepseek reports balance_infos[].total_balance, moonshot data.available_balance,
a new vendor something else — "which is spendable, and is any of it expiring" is a judgement, so an LLM decides
it, never a per-vendor field map). Fail-open where a vendor exposes no balance / the fetch fails / the read
fails: source 'unknown', never an invented number — a can't-check is not a zero.

Mirrors sync.py / catalog.py: a short-TTL cache in SPENDGUARD_HOME/balances.json, refreshed on the `saas sync`
cadence and by `spendguard balances`. The agentic read is cached per (vendor, raw-hash), so an unchanged balance
never re-pays for the extraction. Billed axis: the balance FETCH is $0 (a GET); the one-time read per refresh is
a few tenths of a cent of metered LLM, recorded under intent spendguard:balance-read.
"""
from spendguard.generate.execution import execution_accessors as _execution_accessors

from ...capability_cli_parsing import registered_cli_option_token
import os
import json
import hashlib
import datetime

from ... import config

BALANCE_CACHE = str(config.HOME / "balances.json")
DEFAULT_REFRESH_HOURS = 6            # balances move with usage → shorter TTL than the model catalog

# Measured 2026-08-26 to actually return a balance with a normal API key. URL + auth style per vendor; this is
# provider CONFIG (endpoints, like PROVIDERS base_url), overridable/extendable via config balances.endpoints —
# not a hardcoded balance VALUE. A vendor absent here (openai/anthropic/gemini: no balance with a plain key) has
# no API balance → 'unknown', never a zero.
_ENDPOINTS_DEFAULT = {
    "deepseek": {"url": "https://api.deepseek.com/user/balance", "auth": "bearer"},
    "moonshot": {"url": "https://api.moonshot.ai/v1/users/me/balance", "auth": "bearer"},
}

_BALANCE_SCHEMA = {
    "type": "object",
    "properties": {
        "available": {"type": ["number", "null"]},
        "currency": {"type": ["string", "null"]},
        "expiring": {"type": ["number", "null"]},
        "note": {"type": ["string", "null"]},
    },
    "required": ["available", "currency"],
}
_BALANCE_SYS = ("You read one vendor's account-balance API response and report the balance a caller can SPEND "
                "right now. Return the single spendable AVAILABLE amount (not a lifetime total of top-ups, not a "
                "used/consumed figure), its currency, and — only if the response states it — the amount that will "
                "EXPIRE (else null). If the response carries no spendable balance, available is null. Never invent "
                "a number; report only what the JSON supports.")


def _endpoints():
    """Vendor→{url,auth} balance endpoints: the measured defaults, overlaid with config balances.endpoints (so a
    new vendor's endpoint is added by CONFIG, never a code edit)."""
    out = dict(_ENDPOINTS_DEFAULT)
    cfg = config._cfg_get("balances", "endpoints", None)
    if isinstance(cfg, dict):
        out.update(cfg)
    return out


def _pool_meta(vendor):
    """User-declared pool metadata for a vendor: {auto_topup: bool, expiry: 'YYYY-MM-DD'|None} from config
    balances.pools. Auto-top-up can't be read from the balance API, so the operator states it; absent = a plain
    sunk pool with no known expiry."""
    pools = config._cfg_get("balances", "pools", None) or {}
    m = pools.get(vendor) if isinstance(pools, dict) else None
    return m if isinstance(m, dict) else {}


def _declared(vendor):
    """User-DECLARED prepay for a vendor with NO balance API (openai/anthropic/gemini expose none with a plain key):
    config balances.declared[vendor] = {amount, currency, as_of ('YYYY-MM-DD' the amount was true), auto_reload
    {trigger, to}|null, monthly_cap|null}. The operator STATES it (never guessed); combined with metered spend
    since as_of, it is the declared-minus-spend ledger that fills the 'unknown' gap for the no-API providers."""
    dec = config._cfg_get("balances", "declared", None) or {}
    m = dec.get(vendor) if isinstance(dec, dict) else None
    return m if isinstance(m, dict) else {}


def _spend_since(vendor, as_of):
    """Metered $ this vendor has drawn down SINCE `as_of` (a 'YYYY-MM-DD'), from the GATE ledger — the same countable
    spend reconcile mirrors against provider truth. None (NOT 0.0) when the ledger can't be read: a can't-read must
    NOT read as 'no spend', or declared_balance would report the FULL declared amount as available (overstating money
    in the unsafe direction) — the module's invariant is that a gap stays 'unknown', never a fabricated number."""
    import spendguard.manage.admission.admission_accessors as budget
    try:
        rows = budget.resolve_by_provider_day(since=str(as_of)[:10])
    except Exception:
        return None
    return float(sum(v for (p, _d), v in rows.items() if p == vendor))


def _apply_auto_reload(declared_amount, spent, trigger, to):
    """Current balance of an AUTO-RELOADING prepay: it starts at `declared_amount` and tops up to `to` each time it
    would fall below `trigger` (adding to-trigger of REAL money per reload), so after `spent` drawdown it lands in
    [trigger, to]. A malformed reload (to<=trigger) or none → a plain declared-minus-spend drawdown (floored at 0)."""
    if trigger is None or not to or to <= trigger:
        return max(0.0, declared_amount - spent)
    add = to - trigger
    usable_before_first = declared_amount - trigger        # spend that fits before the first reload fires
    if spent <= usable_before_first:
        return declared_amount - spent
    import math
    reloads = math.ceil((spent - usable_before_first) / add)
    return declared_amount + reloads * add - spent         # stays within [trigger, to]


def declared_balance(vendor):
    """{vendor, available, currency, source, kind, auto_topup, as_of, reloading, ...} from the declared-minus-spend
    ledger, for a vendor with no balance API. available None (source 'unknown') when nothing is declared OR the spend
    ledger can't be read — NEVER a fabricated number (a can't-read is not a full balance). An auto_reload account is
    'on_demand' (fresh money, reloads on use); a plain declared pool is 'sunk_pool'. `reloading`=True flags that spend
    has crossed the reload trigger at least once."""
    d = _declared(vendor)
    amt = d.get("amount")
    unknown = {"vendor": vendor, "available": None, "currency": d.get("currency"), "source": "unknown",
               "kind": "unknown", "auto_topup": False, "as_of": d.get("as_of"), "reloading": False,
               "_note": "no declared balance"}
    if amt is None:
        return unknown
    spent = _spend_since(vendor, d.get("as_of") or "1970-01-01")
    if spent is None:                                      # ledger unreadable → cannot compute drawdown → UNKNOWN
        return {**unknown, "_note": "spend ledger unread"}
    reload_cfg = d.get("auto_reload") if isinstance(d.get("auto_reload"), dict) else None
    if reload_cfg:
        avail = _apply_auto_reload(float(amt), spent, reload_cfg.get("trigger"), reload_cfg.get("to"))
        reloading = spent > (float(amt) - float(reload_cfg.get("trigger") or 0))
    else:
        avail = max(0.0, float(amt) - spent)
        reloading = False
    return {"vendor": vendor, "available": round(avail, 4), "currency": d.get("currency") or "USD",
            "source": "declared", "kind": ("on_demand" if reload_cfg else "sunk_pool"),
            "auto_topup": bool(reload_cfg), "as_of": d.get("as_of"), "reloading": reloading,
            "monthly_cap": d.get("monthly_cap"), "spent_since": round(spent, 4)}


def fetch_balance_raw(vendor, timeout_s=15):
    """The vendor's raw balance JSON (dict), or None when there is no endpoint / no key / the GET fails. $0 — a
    GET, no generation. Never raises: a discovery failure is a None (can't-check), not an exception."""
    ep = _endpoints().get(vendor)
    if not ep:
        return None
    spec = _execution_accessors.PROVIDERS.get(vendor) or {}
    key = config.api_key(spec.get("key_env") or "")
    if not key:
        return None
    hdr = ({"x-api-key": key, "anthropic-version": "2023-06-01"} if ep.get("auth") == "xapi"
           else {"Authorization": "Bearer " + key})
    try:
        import urllib.request
        req = urllib.request.Request(ep["url"], headers=hdr)
        body = urllib.request.urlopen(req, context=config.ssl_context(), timeout=timeout_s).read().decode()
        d = json.loads(body)
        return d if isinstance(d, dict) else {"_raw": d}
    except Exception:
        return None


def extract_available(vendor, raw, run=True):
    """{available, currency, expiring, note} read AGENTICALLY from a vendor's raw balance JSON — which field is
    the spendable balance is a judgement that differs per vendor, so an LLM decides it (never a per-vendor field
    map). run=False estimates only (no spend). On any failure returns available=None (source stays 'unknown' —
    never a fabricated number). The WHOLE response is shown to the model (a balance body is tiny; never truncate
    what an LLM must read, or the balance/expiry field could be the part cut off)."""
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
    prompt = (f"Vendor: {vendor}\nIts account-balance API returned this JSON:\n{json.dumps(raw)}\n\n"
              "Report the spendable available balance now as JSON matching this schema:\n"
              f"{json.dumps(_BALANCE_SCHEMA)}")
    try:
        if not run:
            return {"available": None, "currency": None, "expiring": None, "note": "estimate-only"}
        import spendguard.manage.admission.admission_accessors as plan_admission
        _meta = plan_admission.resolve_ready_meta_model(config.advisor_model(), prompt)   # off a capped plan to a READY provider
        with _call_corpus_accessors.resolve_calls_context(intent="spendguard:balance-read"):
            # NO hardcoded cap: the reply IS content (the balance number), so a literal max_tokens would be a cap on
            # a content call — the exact truncate-to-wrong-number defect. The sig lets _call_guarded floor + measure
            # the budget and clamp it to the model ceiling, so a tiny JSON reply is never cut off.
            r = _execution_accessors.resolve_call(_meta, prompt, system=_BALANCE_SYS,
                              sig="spendguard:balance-read", no_metered_fallback=True)
        if r.get("error"):
            return {"available": None, "currency": None, "expiring": None, "note": f"read failed: {r.get('error')}"}
        import re
        blob = re.search(r"\{.*\}", r.get("text") or "", re.S)   # PARSE the JSON envelope; the model already decided
        if not blob:
            return {"available": None, "currency": None, "expiring": None, "note": "no json"}
        from spendguard.generate.work_integrity import check_item
        if not check_item(blob.group(0), _BALANCE_SCHEMA)[0]:
            return {"available": None, "currency": None, "expiring": None, "note": "invalid balance response"}
        result = json.loads(blob.group(0))
        if result["available"] is None and not result.get("note"):
            result["note"] = "no spendable balance identified"
        return result
    except Exception as e:
        return {"available": None, "currency": None, "expiring": None, "note": f"read error: {e}"}


def _load_cache():
    try:
        with open(BALANCE_CACHE) as f:
            return json.load(f)
    except Exception:
        return {}


def vendor_balance(vendor, refresh=False):
    """{vendor, available, currency, source, kind, expiring, auto_topup, expiry, as_of} for one vendor.
      source 'api'       — the vendor's balance endpoint answered and the agentic read produced a number;
      source 'api-stale' — a cached number is kept because the endpoint was momentarily unreachable this refresh;
      source 'unknown'   — no endpoint / no key / fetch failed / read failed → available None (never a zero).
      kind   'on_demand' when the operator declared auto-top-up (fresh spend, no idle-pool incentive), else
             'sunk_pool' (manual prepay worth drawing down) — only meaningful when there IS an available number.
    Cached; the agentic read is skipped when the raw balance is byte-identical to the cached one (raw-hash)."""
    if vendor not in _endpoints() and _declared(vendor).get("amount") is not None:
        return declared_balance(vendor)      # no balance API (openai/anthropic/gemini) → the declared-minus-spend ledger
    cache = _load_cache()
    cached = (cache.get("vendors") or {}).get(vendor) or {}
    meta = _pool_meta(vendor)
    auto = bool(meta.get("auto_topup"))
    raw = fetch_balance_raw(vendor) if (refresh or not cached) else cached.get("_raw")
    if raw is None:
        # keep a prior good number if we merely couldn't re-reach the endpoint this time, but flag the source
        avail = cached.get("available")
        return {"vendor": vendor, "available": avail, "currency": cached.get("currency"),
                "expiring": cached.get("expiring"), "as_of": cached.get("as_of"),
                "source": "api-stale" if avail is not None else "unknown",
                "kind": ("on_demand" if auto else "sunk_pool") if avail is not None else "unknown",
                "auto_topup": auto, "expiry": meta.get("expiry"),
                "_note": "balance endpoint unavailable or not configured"}
    rawhash = hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()[:16]
    if cached.get("_rawhash") == rawhash and cached.get("available") is not None:
        ext = {k: cached.get(k) for k in ("available", "currency", "expiring")}   # unchanged → reuse the read ($0)
    else:
        ext = extract_available(vendor, raw)
    avail = ext.get("available")
    return {"vendor": vendor, "available": avail, "currency": ext.get("currency"), "expiring": ext.get("expiring"),
            "source": "api" if avail is not None else "unknown",
            "kind": ("on_demand" if auto else "sunk_pool") if avail is not None else "unknown",
            "auto_topup": auto, "expiry": meta.get("expiry"),
            "as_of": cached.get("as_of"), "_raw": raw, "_rawhash": rawhash, "_note": ext.get("note")}


def refresh_balances(vendors=None):
    """Re-fetch + re-read every keyed vendor's balance and write the cache atomically. Returns the per-vendor
    result list. $0 fetches; the agentic read runs only for a vendor whose raw balance changed."""
    provs = list(vendors) if vendors else sorted(_endpoints())
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    out = {}
    for v in provs:
        b = vendor_balance(v, refresh=True)
        b["as_of"] = now
        out[v] = b
    config.update_json(BALANCE_CACHE, lambda _d: {"_fetched": now, "vendors": out},
                       quarantine_unparseable=True)   # rebuildable cache: a corrupt file is moved aside + rewritten,
    #                                                    never a silent decline the caller reports as a fresh fetch
    return list(out.values())


def cache_age_hours():
    try:
        ts = datetime.datetime.fromisoformat(_load_cache()["_fetched"])
        return max(0.0, (datetime.datetime.now(datetime.timezone.utc) - ts).total_seconds() / 3600.0)
    except Exception:
        return None


def refresh_balances_if_stale():
    """Re-read balances only when older than balances.refresh_hours (default 6; 0 disables), at the top of
    `saas sync` — the same no-dedicated-scheduler pattern as prices/catalog (uniquely named, not the bare
    refresh_if_stale that sync.py already owns). Fail-open: an error leaves the existing cache in effect and is
    reported, never raised."""
    try:
        hours = float(os.environ.get("SPENDGUARD_BALANCES_REFRESH_HOURS")
                      or config._cfg_get("balances", "refresh_hours", DEFAULT_REFRESH_HOURS))
    except Exception:
        hours = float(DEFAULT_REFRESH_HOURS)
    if hours <= 0:
        return {"skipped": "balances.refresh_hours=0"}
    age = cache_age_hours()
    if age is not None and age < hours:
        return {"fresh": True, "age_hours": round(age, 2)}
    try:
        rows = refresh_balances()
        return {"refreshed": True, "vendors": len(rows)}
    except Exception as e:
        return {"error": str(e)[:120], "note": "existing balances cache still in effect"}


def all_balances(refresh=False):
    """Per-vendor balance for EVERY provider we can price: the API-endpoint vendors (deepseek/moonshot — real
    balance) PLUS every config-declared vendor with no endpoint (openai/anthropic/gemini — declared-minus-spend).
    One 'how much is available' view across all providers, from cache (or a live refresh of the API ones)."""
    api_rows = refresh_balances() if refresh else (list((_load_cache().get("vendors") or {}).values()) or refresh_balances())
    # vendor names are canonical provider ids (_execution_accessors.PROVIDERS keys — a controlled vocabulary, no aliases); the
    # only slip is case, so dedup case-insensitively (a mechanical case-fold, not a semantic match) to avoid a
    # declared vendor also shown from the API path.
    seen = {(r.get("vendor") or "").lower() for r in api_rows}
    declared_cfg = config._cfg_get("balances", "declared", None) or {}
    declared_rows = [declared_balance(v) for v in sorted(declared_cfg) if v.lower() not in seen]
    return api_rows + declared_rows


def main(argv=None):
    """`spendguard balances` — show available metered credit per vendor, split sunk-pool vs on-demand."""
    import sys
    fresh = not (argv and registered_cli_option_token('balances/--cached') in argv)
    print("Reading per-vendor metered balances (endpoint GET = $0; the field-read is a tiny cached LLM call)…")
    rows = all_balances(refresh=fresh)
    print(f"\n  {'vendor':10} {'available':>14}  {'kind':10} {'source':10} expiry")
    sunk = 0.0
    for b in sorted(rows, key=lambda r: (r.get("kind") or "z", -(r.get("available") or 0))):
        amt = b.get("available")
        cur = (b.get("currency") or "").upper()
        disp = f"{amt:,.2f} {cur}" if amt is not None else "unknown"
        exp = b.get("expiry") or (f"expiring {b.get('expiring')}" if b.get("expiring") else "")
        print(f"  {b['vendor']:10} {disp:>14}  {b.get('kind') or '—':10} {b.get('source') or '—':10} {exp}")
        if b.get("kind") == "sunk_pool" and amt and (cur in ("USD", "")):
            sunk += amt
    print(f"\n  idle sunk-pool credit (USD, worth drawing down first): ${sunk:,.2f}")
    print("  note: 'on_demand' vendors auto-top-up (fresh spend on use); declare them via config balances.pools.",
          file=sys.stderr)
    return 0
