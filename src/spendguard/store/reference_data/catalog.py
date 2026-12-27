"""Live model-catalog CACHE — the served-list store that lets the dispatch pre-flight ground a model id against
what a provider ACTUALLY serves right now ($0, no per-call latency), so a stale id (remembered from a past
session; Gemini rotates ids weekly) is caught AT dispatch instead of surfacing as a mystery provider 404.

This module is CACHE ONLY. The served-list PRIMITIVE and the pre-flight decision live in vendor_call
(serves / served_check / closest_served) — that is where a caller reads them; this file just keeps the list
fresh so served_check answers a served id from cache without a network call.

Mirrors sync.py (the price-breadth cache): a per-provider list of live model ids is fetched with a short TTL,
cached in SPENDGUARD_HOME/served_model_ids.json, refreshed on the `saas sync` cadence and by `spendguard sync-catalog`.
The FETCH is not reinvented — it reuses _execution_accessors.resolve_list_models(), which GETs each provider's /models list ($0)
and returns ids in the DISPATCH form (its own `_dispatch_form` strips Gemini's `models/` listing prefix), so the
cached ids compare directly against a requested id. live_model_ids(vendor) returns the cached list, or None when
this vendor was never cached — None is 'not maintained here', which served_check treats as 'unchecked' (proceed),
never as 'no'.
"""
from spendguard.generate.execution import execution_accessors as _execution_accessors
from . import reference_data_accessors as _reference_data_accessors
import os
import json
import datetime
import time

from ... import config

CATALOG_CACHE = str(config.HOME / "served_model_ids.json")
DEFAULT_REFRESH_HOURS = 12          # ids rotate over days/weeks, not hours; 12h keeps it fresh without churn
LANE_LISTING_REFRESH_REQUEST = config.HOME / "lane_listing_refresh.request"

_CACHE_MEM = {"mtime": None, "data": None}     # in-process memo, invalidated by file mtime (dispatch never re-reads disk needlessly)
_WARNED = set()                                 # warn at most once per provider per process on the "unknown" path


def pull_live_catalog(providers=None, timeout_s=20):
    """Fetch the live model-id list for every KEYED provider (or the given subset) via _execution_accessors.resolve_list_models and
    write the cache atomically. Returns (n_providers_ok, n_ids, errors_by_provider). Fail-soft PER provider: one
    provider's fetch error is recorded and the rest still cache — a partial catalog is better than none, and the
    error is surfaced, never silent."""
    provs = list(providers) if providers else sorted(_execution_accessors.PROVIDERS)
    models, errors, ceilings = {}, {}, {}
    for prov in provs:
        spec = _execution_accessors.PROVIDERS.get(prov)
        if not spec:
            errors[prov] = "unknown provider"
            continue
        if not config.api_key(spec.get("key_env") or ""):
            continue                            # no key → we don't call it, so we don't catalog it (not an error)
        try:
            res = _execution_accessors.resolve_list_models(prov, timeout_s=timeout_s)
        except Exception as e:
            errors[prov] = str(e)[:120]
            continue
        if res.get("error"):
            errors[prov] = str(res["error"])[:120]
            continue
        mods = res.get("models") or []
        ids = sorted({m.get("id") for m in mods if m.get("id")})   # list_models returns dispatch form
        if ids:
            models[prov] = ids
            # carry the vendor's own published OUTPUT ceiling where /models exposes one (deepseek/moonshot do;
            # OpenAI/Anthropic /models don't — pricing.max_output_tokens covers those). So the ceiling that clamps
            # a budget is IN the catalog, not a per-model auto-heal guess that poisons.
            c = {m["id"]: int(m["max_output_tokens"]) for m in mods if m.get("id") and m.get("max_output_tokens")}
            if c:
                ceilings[prov] = c
        else:
            errors[prov] = "provider returned an empty model list"
    # SUBSCRIPTION-lane served-sets, recorded SEPARATELY from the metered `models`: a lane serves under its OWN id
    # namespace (agy's gemini ids carry a reasoning-tier suffix — gemini-3.1-pro-high — that the metered Gemini API
    # never lists), so a served-check must union the two while metered-only callers keep the clean metered
    # namespace. Key-INDEPENDENT: agy runs on OAuth, so this populates even with no metered Gemini key. The
    # `gemini-` filter is namespace-prefix parsing (agy also serves claude-*/gpt-oss-*), not a meaning judgement —
    # the vendor's own id convention names the family. Fail-soft: agy absent → no lane_models, no regression.
    lane_models = {}
    lane_listing = {}
    try:
        listing_observed_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        agy_gemini = sorted({m for m in _execution_accessors.resolve_model_ids() if m.startswith("gemini-")})
        if agy_gemini:
            lane_listing["gemini"] = agy_gemini
            # A successful listing is authoritative for previously listed lane ids.
            # An empty/error result is not evidence of an empty subscription.
            reconcile_lane_listing_marks("gemini", agy_gemini, observed_at=listing_observed_at)
    except Exception as e:
        errors["gemini/agy-lane"] = str(e)[:120]          # namespaced so it is not read as a metered-fetch error
    fetched = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    out = {"_fetched": fetched,
           "models": models, "lane_models": lane_models, "errors": errors, "ceilings": ceilings}
    config.update_json(CATALOG_CACHE, lambda d: {**(d or {}), **out,
                       "lane_models": (d or {}).get("lane_models", lane_models),
                       "lane_listing_fetched": {**((d or {}).get("lane_listing_fetched") or {}),
                                                **{lane: listing_observed_at for lane in lane_listing}},
                       "lane_listing": {**((d or {}).get("lane_listing") or {}), **lane_listing}},
                       quarantine_unparseable=True)       # rebuildable cache: recover a corrupt file, don't silently decline
    _CACHE_MEM["mtime"] = None                             # force the memo to reload the freshly-written file
    return len(models), sum(len(v) for v in models.values()), errors


def _load_catalog():
    """The cached catalog dict, or None if absent/unreadable. Memoised by file mtime so the dispatch path reads
    disk only when the cache actually changed."""
    try:
        st = os.stat(CATALOG_CACHE)
    except OSError:
        return None
    if _CACHE_MEM["mtime"] != st.st_mtime:
        try:
            with open(CATALOG_CACHE) as f:
                _CACHE_MEM["data"] = json.load(f)
            _CACHE_MEM["mtime"] = st.st_mtime
        except Exception:
            return None
    return _CACHE_MEM["data"]


def live_model_ids(provider):
    """The provider's fresh live id list on the METERED API, or None when it is NOT positively known (no cache, or
    this provider is absent from the cache / its last fetch errored). None means 'cannot check', never 'no models'
    — the caller must treat it as unverifiable, not as a stale id. METERED namespace only, on purpose: a caller
    that needs a metered id (reliability's probe target) must never be handed a lane-only id (see lane_model_ids /
    served)."""
    data = _load_catalog()
    if not data:
        return None
    ids = (data.get("models") or {}).get(provider)
    return list(ids) if ids else None


def lane_model_ids(provider):
    """The provider's SUBSCRIPTION-lane served ids — the lane's OWN id namespace, which can DIFFER from the metered
    API's (agy serves gemini under reasoning-tier-suffixed ids the metered catalog never lists). Recorded in the
    catalog at pull time under data['lane_models'][provider]; None when not present (a pre-lane-models cache, or no
    such lane for this provider). Kept SEPARATE from live_model_ids so the metered namespace stays clean."""
    data = _load_catalog()
    if not data:
        return None
    ids = (data.get("lane_models") or {}).get(provider)
    return list(ids) if ids else None


def lane_listing_model_ids(lane):
    """Return a fresh complete subscription CLI listing, distinct from observed successes."""
    data = _load_catalog() or {}
    ids = (data.get("lane_listing") or {}).get(lane)
    fetched = (data.get("lane_listing_fetched") or {}).get(lane)
    try:
        age = (datetime.datetime.now(datetime.timezone.utc) - datetime.datetime.fromisoformat(fetched)).total_seconds()
        hours = float(os.environ.get("SPENDGUARD_CATALOG_REFRESH_HOURS")
                      or config._cfg_get("catalog", "refresh_hours", DEFAULT_REFRESH_HOURS))
        return list(ids) if ids and hours > 0 and age < hours * 3600 else None
    except (TypeError, ValueError):
        return None


def request_lane_listing_refresh():
    """Persist a coalesced request for the queue maintenance owner."""
    LANE_LISTING_REFRESH_REQUEST.parent.mkdir(parents=True, exist_ok=True)
    LANE_LISTING_REFRESH_REQUEST.touch(exist_ok=True)


def reconcile_lane_listing_marks(lane, ids, *, observed_at=None):
    """Reconcile a complete listing through the audited mark writer.

    The observation timestamp belongs to the listing request, before the vendor
    replies. A rejection learned during a slow listing must survive its later
    catalog write. The writer checks each mark's timestamp under its lock.
    """
    from spendguard.analyze.measurement import audit_merge_lane_marks
    from . import model_catalog
    previous = set(lane_model_ids(lane) or [])
    for model_id, record in model_catalog.all_records().items():
        spellings = (record.get("lane_spellings") or {}).get(lane) or []
        if spellings:
            previous.update([model_id, *spellings])
    listed = set(ids)
    # A complete listing can clear only marks for models it actually returned.
    # Missing models remain unserved, including historical lane spellings.
    # The locked merge performs the final per-mark chronology check.
    # No request-path caller needs to read the ledger to resolve this race.
    # Unknown mark dates remain conservative until audited evidence changes.
    # Listing evidence is dated once and passed unchanged to the writer.
    rejected = (set(lane_unserved_ids(lane) or []) | (previous - listed)) - listed
    observed_at = observed_at or datetime.datetime.now(datetime.timezone.utc).isoformat()
    audit_merge_lane_marks(lane, ids, sorted(rejected), asof=observed_at,
                           basis="fresh lane listing", listing_ids=ids)


def maintain_requested_lane_listing(*, deadline_at):
    """Refresh a requested listing within the queue owner's remaining time budget."""
    if not LANE_LISTING_REFRESH_REQUEST.exists():
        return {"status": "idle"}
    remaining = deadline_at - time.monotonic()
    if remaining <= 0:
        return {"status": "deferred"}
    LANE_LISTING_REFRESH_REQUEST.unlink(missing_ok=True)
    try:
        listing_observed_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        ids = sorted({model for model in _execution_accessors.resolve_model_ids(timeout_s=remaining)
                      if model.startswith("gemini-")})
        if not ids:
            request_lane_listing_refresh()
            return {"status": "deferred", "reason": "listing unavailable"}
        reconcile_lane_listing_marks("gemini", ids, observed_at=listing_observed_at)
        config.update_json(CATALOG_CACHE, lambda data: {**(data or {}),
                           "lane_listing": {**((data or {}).get("lane_listing") or {}), "gemini": ids},
                           "lane_listing_fetched": {**((data or {}).get("lane_listing_fetched") or {}),
                                                    "gemini": listing_observed_at}},
                           quarantine_unparseable=True)
        _CACHE_MEM["mtime"] = None
        return {"status": "complete", "count": len(ids)}
    except Exception:
        request_lane_listing_refresh()
        raise


def lane_unserved_ids(lane):
    """Model ids a LANE is MEASURED to no longer serve — e.g. a plan dropped a model (codex-cli 0.160.1 dropped
    gpt-5.6-sol on 2026-10-06 while the metered OpenAI API still lists it). Written by lane_servability from the
    ledger, kept SEPARATE from lane_model_ids (served) so a dispatch pre-flight can refuse/resolve a known-dead
    (lane, model) with no round-trip. Keyed by LANE (codex/claude-code/…), not the metered provider — the whole
    point is that the lane differs from metered. None when nothing is recorded for this lane (never read as
    'all served')."""
    data = _load_catalog()
    if not data:
        return None
    ids = (data.get("lane_unserved") or {}).get(lane)
    return list(ids) if ids else None


def lane_unserved_mark_times(lane):
    """Return individual mark times, with the old catalog timestamp for legacy entries."""
    from . import model_catalog
    return model_catalog.catalog_lane_mark_times(_load_catalog(), lane, lane_unserved_ids(lane))


def merge_lane_observation(lane, served_ids, rejected_ids, asof=None, *, audit_transition=None,
                           retain_rejected=False, listing_ids=None):
    """MERGE a lane's MEASURED served/rejected model sets into the catalog cache (a state-modifying read-modify-write,
    not a log line) — lane_models[lane] (served, UNIONED with any already present so an agy-pulled set is never
    dropped) and lane_unserved[lane] (rejected). A model that is now rejected is removed from served so the two sets
    can never disagree. Additive + idempotent: re-recording rewrites ONLY this lane's two sets + its asof stamp,
    never another lane's and never the metered `models`. The one writer is config.update_json (atomic, +backup),
    like pull_live_catalog. retain_rejected merges rejected ids under the write lock, so concurrent observations
    cannot clear one another. Returns the written (served, rejected)."""
    import datetime as _dt
    served_ids = sorted({m for m in (served_ids or []) if m})
    rejected_ids = sorted({m for m in (rejected_ids or []) if m})
    marked_now = _dt.datetime.now(_dt.timezone.utc).isoformat()
    stamp = asof or marked_now

    from . import model_catalog
    committed_rejected = []
    def merge_lane_observation_snapshot(data):
        effective_rejected = rejected_ids
        if retain_rejected:
            previous = ((data or {}).get("lane_unserved") or {}).get(lane) or []
            effective_rejected = sorted(set(previous) | set(rejected_ids))
        if listing_ids is not None:
            # The catalog can change between the listing read and this locked
            # update. Recheck individual marks here, rather than trusting the
            # earlier snapshot used to prepare the audit transition.
            previous = set(((data or {}).get("lane_unserved") or {}).get(lane) or [])
            listed = set(listing_ids)
            protected = {model for model in listed & previous
                         if model_catalog.catalog_mark_is_newer_than_observation(data, lane, model, stamp)}
            # The listing removes older marks and keeps newer or undated ones;
            # unrelated models keep their current durable rejection state.
            # This calculation uses the state under the atomic update lock.
            effective_rejected = sorted(((previous | set(rejected_ids)) - listed) | protected)
        committed_rejected[:] = effective_rejected
        return model_catalog.merge_audited_lane_observation(
            data, lane, served_ids, effective_rejected,
            stamp if listing_ids is not None else marked_now, stamp, audit_transition)
    config.update_json(
        CATALOG_CACHE,
        merge_lane_observation_snapshot,
        quarantine_unparseable=True,
    )
    _CACHE_MEM["mtime"] = None                             # force the memo to reload the freshly-written file
    return served_ids, committed_rejected


def served(provider, model):
    """True / False / None — is `model` servable for `provider` on ANY route spendguard knows: the metered API
    catalog OR a subscription lane's own namespace. None = cannot check (NEITHER is known) — a caveat, never read
    as 'no'. This is the check a PREFLIGHT wants ('will this call fire, or into the dark?') across BOTH namespaces,
    so an agy-routed gemini id (gemini-3.1-pro-high) reads served even though it is absent from the metered
    catalog. live_model_ids stays metered-only for callers that specifically need the metered namespace."""
    metered = live_model_ids(provider)
    lane = lane_model_ids(provider)
    if metered is None and lane is None:
        return None
    return model in (set(metered or []) | set(lane or []))


def model_ceiling(vendor, model):
    """The vendor's published max OUTPUT tokens for a model, from the cached live /models listing — where the
    vendor exposes it (deepseek/moonshot include it; OpenAI/Anthropic /models do not, and pricing.max_output_tokens
    covers those). None when not known → the caller falls back to the synced limits cache, then heals. Ids are the
    dispatch form, so a requested id matches directly."""
    data = _load_catalog()
    if not data:
        return None
    c = (data.get("ceilings") or {}).get(vendor)
    if not isinstance(c, dict):
        return None
    v = c.get(model) or c.get(model.split(":", 1)[-1])
    try:
        return int(v) if v else None
    except (TypeError, ValueError):
        return None


_reference_data_accessors.set_model_ceiling_resolver(model_ceiling)


def catalog_age_hours():
    """Age of the catalog cache in hours, or None if absent/unreadable (= needs a fetch)."""
    data = _load_catalog()
    try:
        ts = datetime.datetime.fromisoformat(data["_fetched"])
        return max(0.0, (datetime.datetime.now(datetime.timezone.utc) - ts).total_seconds() / 3600.0)
    except Exception:
        return None


def note_unknown_once(provider):
    """Emit the 'catalog not synced for this provider' notice at most once per provider per process (the
    warn+proceed path). Returns True the first time (so the caller can print), False after."""
    if provider in _WARNED:
        return False
    _WARNED.add(provider)
    return True


def refresh_catalog_if_stale():
    """Re-fetch the catalog only when older than catalog.refresh_hours (default 12; 0 disables), at the top of
    `saas sync` — the same no-dedicated-scheduler pattern as sync.refresh_if_stale for prices. Strictly fail-open:
    a failed fetch leaves the existing cache in effect and reports the error rather than raising."""
    try:
        hours = float(os.environ.get("SPENDGUARD_CATALOG_REFRESH_HOURS")
                      or config._cfg_get("catalog", "refresh_hours", DEFAULT_REFRESH_HOURS))
    except Exception:
        hours = float(DEFAULT_REFRESH_HOURS)
    if hours <= 0:
        return {"skipped": "catalog.refresh_hours=0"}
    age = catalog_age_hours()
    if age is not None and age < hours:
        return {"fresh": True, "age_hours": round(age, 2)}
    try:
        n_prov, n_ids, errors = pull_live_catalog()
        return {"refreshed": True, "providers": n_prov, "ids": n_ids, "errors": errors}
    except Exception as e:
        return {"error": str(e)[:120], "note": "existing catalog cache still in effect"}


def main(argv=None):
    """`spendguard sync-catalog` — refresh the live model catalog now and print a per-provider summary."""
    import sys
    print("Syncing live model catalogs from each keyed provider's /models list ($0, no generation)…")
    try:
        n_prov, n_ids, errors = pull_live_catalog()
    except Exception as e:
        print(f"  error: {e}", file=sys.stderr)
        return 1
    data = _load_catalog() or {}
    for prov, ids in sorted((data.get("models") or {}).items()):
        print(f"  {prov:12} {len(ids):4} live ids  (e.g. {', '.join(ids[:3])}…)")
    for prov, msg in sorted((data.get("errors") or {}).items()):
        print(f"  {prov:12} not cataloged: {msg}", file=sys.stderr)
    print(f"\n  {n_prov} providers, {n_ids} live model ids cached → {CATALOG_CACHE}")
    # Also pull the server's spendguard-CURATED overlay (embed batch ceilings, verified prices, reasoning floors, …)
    # into catalog_synced.json, which model_catalog layers ABOVE the shipped floor — so a curated fact the server
    # carries reaches THIS install with no package release (the data-plane T2 client half). Source-owned row as_of
    # travels inside each record unchanged; this local pull/cache time is not row freshness. sync_catalog_overlay is
    # FAIL-OPEN internally (no server / unreachable → 0, the existing overlay kept; a deliberate spend/deadline stop
    # propagates), so it needs no wrapper here.
    from ... import model_catalog
    from ...egress import saas_accessors
    from .catalog_seed_rendering import CatalogUnsupportedModelFields
    try:
        n_cur = saas_accessors.resolve_sync_catalog_overlay()
    except CatalogUnsupportedModelFields as error:
        print(f"  curated overlay not synced: {error}", file=sys.stderr)
        return 1
    if n_cur:
        print(f"  curated overlay: {n_cur} models synced (source dates preserved) → {model_catalog.catalog_authoring_path()}")
    return int(bool(getattr(n_cur, "skipped", 0)))


_reference_data_accessors.set_lane_model_ids_resolver(lambda *args, **kwargs: lane_model_ids(*args, **kwargs))
_reference_data_accessors.set_lane_listing_model_ids_resolver(lane_listing_model_ids)
_reference_data_accessors.set_request_lane_listing_refresh_resolver(request_lane_listing_refresh)
_reference_data_accessors.set_lane_unserved_ids_resolver(lambda *args, **kwargs: lane_unserved_ids(*args, **kwargs))
_reference_data_accessors.set_live_model_ids_resolver(lambda *args, **kwargs: live_model_ids(*args, **kwargs))
_reference_data_accessors.set_merge_lane_observation_resolver(
    lambda *args, **kwargs: merge_lane_observation(*args, **kwargs)
)
_reference_data_accessors.set_note_unknown_once_resolver(lambda *args, **kwargs: note_unknown_once(*args, **kwargs))
_reference_data_accessors.set_refresh_catalog_if_stale_resolver(
    lambda *args, **kwargs: refresh_catalog_if_stale(*args, **kwargs)
)

_reference_data_accessors.set_lane_unserved_mark_times_resolver(lane_unserved_mark_times)
