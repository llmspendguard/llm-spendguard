"""Reconcile ACTUAL Anthropic (Claude/Opus 4.8) batch spend from real billed tokens.

Anthropic's batch LIST endpoint has no usage field, so we download each ended
batch's results and sum per-result usage (priced per-result by its own model via
canonical pricing.py, cache-aware). Per-batch sums are cached locally so daily
runs only fetch NEW batches (results expire 29d after creation).

ZERO paid calls (results download is free). Exempt from the spend gate.

LIMITATION: only BATCH usage is visible. Real-time Claude calls (e.g. the LOINC
Opus judge running via ThreadPool) are NOT captured — that needs an Admin API key
(/v1/organizations/cost_report). Flagged in output.

  python scripts/reconcile_anthropic_spend.py [--since YYYY-MM-DD] [--by-day]
"""


from ...capability_cli_parsing import add_registered_cli_argument
import os, json, argparse
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from http import HTTPStatus
from urllib.error import HTTPError

from ... import pricing
from ...config import ANTHROPIC_CACHE as CACHE_PATH, api_key as _api_key, KEYS_ENV as _KEYS_ENV
CACHE_PATH = str(CACHE_PATH)
ANTHROPIC_BATCH_ENDPOINT = "https://api.anthropic.com/v1/messages/batches"
ANTHROPIC_LEGACY_REFRESH_LIMIT = 20
ANTHROPIC_CACHED_USAGE_FIELDS = ("in", "out", "cread", "ccreate")
_anthropic_legacy_refresh_limit = ContextVar("anthropic_legacy_refresh_limit", default=0)


def _anthropic_key():
    k = _api_key("ANTHROPIC_API_KEY")
    if not k:
        # RAISE, not sys.exit: SystemExit is a BaseException that escapes `except Exception` guards in degradable
        # callers (leak_line / `spendguard doctor`). The CLI catches RuntimeError for a clean one-line exit.
        # name the file `init` actually CREATES (keys.env). Pointing at the legacy .env sent users to write a
        # file nothing scaffolds — reported live 2026-07-16 ("I thought we moved to keys.env?").
        raise RuntimeError(f"ANTHROPIC_API_KEY not found (set it in the environment, or add it to {_KEYS_ENV})")
    return k


def _h(k):
    return {"x-api-key": k, "anthropic-version": "2023-06-01"}


def _get_text(url, k):
    """Raw body text from the Anthropic API (batch RESULTS are JSONL, not JSON). A module-level seam so the
    offline test can stub the transport; the socket itself is opened in exactly one place."""
    from ... import config
    return config.api_get_text(url, _h(k))


def _anthropic_get(url, k):
    """Parsed JSON from the Anthropic API. Delegates to config.api_get — this had no timeout and handed the
    caller an unread, unclosed response object."""
    from ... import config
    return config.api_get(url, _h(k))


def list_batches(k):
    rows, after = [], None
    while True:
        u = ANTHROPIC_BATCH_ENDPOINT + "?limit=100" + (f"&after_id={after}" if after else "")
        d = _anthropic_get(u, k)
        rows.extend(d["data"])
        if d.get("has_more"):
            after = d["data"][-1]["id"]
        else:
            return rows


# The same dict object pricing.UNPRICED_SEEN holds — this module's private copy WAS the duplicate.
UNKNOWN_MODELS = pricing.UNPRICED_SEEN  # model -> result count, for models missing from pricing.py (never guessed)


def _price_tokens(model, fresh_in, cread, ccreate, out):
    """Cost for a token BREAKDOWN (fresh input / cache-read / cache-creation / output), cache-aware, via
    pricing.py batch rates. Unknown/unpriceable model -> record + return 0 (never guess, never crash).

    THE shared per-token math, so _anthropic_batch_reconciliation_cost (per-result) and cost_by_day (per-model re-price) can never diverge on
    how cache tokens are priced — the bug that let cost_by_day silently drop all cache-token spend."""
    try:
        p = pricing.price(model)
        # THE THIRD COPY of the same unsourced rate — this one prices real Anthropic batch spend. All read the
        # published fact from the table: batch cache-read at its own rate, a 5-minute cache WRITE at 1.25x base.
        bin_, bout = p["batch_in"], p["batch_out"]
        bcache = p.get("batch_cached_in")
        if bcache is None:
            bcache = bin_                # unknown is charged at full batch input — never cheaper than reality
        ccreate_rate = bin_ * pricing.CACHE_WRITE_5M_MULTIPLIER
        return (fresh_in * bin_ + cread * bcache + ccreate * ccreate_rate + out * bout) / 1e6
    except (KeyError, TypeError, ValueError):
        UNKNOWN_MODELS[model] = UNKNOWN_MODELS.get(model, 0) + 1
        return 0.0


def _anthropic_batch_reconciliation_cost(model, u):
    """Cost for one result's usage dict, cache-aware. Thin wrapper over _price_tokens (Anthropic input_tokens is
    the uncached/fresh count; cache-read and cache-creation are separate)."""
    return _price_tokens(model, u.get("input_tokens", 0), u.get("cache_read_input_tokens", 0),
                         u.get("cache_creation_input_tokens", 0), u.get("output_tokens", 0))


def _anthropic_cached_batch_usage(lines):
    """Price the complete results stream and retain its per-model usage."""
    # A batch can contain results from more than one model. Price each result
    # using its own model before summing; the per-model token breakdown allows
    # later price corrections without fetching expired results again.
    # Empty or malformed records have no usable message and are skipped, as
    # in the original refresh path. Unknown model prices remain tracked by the
    # shared pricing function rather than being inferred from another model.
    by_model = {}
    cost = 0.0
    coverage_priced_results = 0
    priced_results = 0
    for ln in lines:
        try:
            obj = json.loads(ln)
        except ValueError:
            # A malformed JSONL row must not abort this batch or later batches;
            # the remaining parseable results still contribute to daily totals.
            continue
        msg = obj.get("result", {}).get("message", {}) if isinstance(obj, dict) else {}
        if not msg:
            continue
        cost, usable = _accumulate_anthropic_result(msg, by_model, cost)
        coverage_priced_results += int(usable)
        priced_results += 1
    return cost, by_model, coverage_priced_results, priced_results


def _accumulate_anthropic_result(msg, by_model, cost):
    """Preserve the historical per-model sums while assessing result coverage."""
    mdl = pricing.normalize(msg.get("model", "claude-opus-4-8"))
    u = msg.get("usage", {})
    c = _anthropic_batch_reconciliation_cost(mdl, u)
    from .anthropic_coverage_evidence import anthropic_result_has_usable_price
    usable = anthropic_result_has_usable_price(msg, mdl)
    m = by_model.setdefault(mdl, {"in": 0, "out": 0, "cread": 0, "ccreate": 0, "cost": 0.0})
    m["in"] += u.get("input_tokens", 0); m["out"] += u.get("output_tokens", 0)
    m["cread"] += u.get("cache_read_input_tokens", 0)
    m["ccreate"] += u.get("cache_creation_input_tokens", 0)
    m["cost"] += c
    if not usable:
        m["unpriced_results"] = m.get("unpriced_results", 0) + 1
    return cost + c, usable


@contextmanager
def anthropic_legacy_refresh_scope(limit=ANTHROPIC_LEGACY_REFRESH_LIMIT):
    """Permit bounded legacy repair only inside the background sync owner."""
    token = _anthropic_legacy_refresh_limit.set(limit)
    try:
        yield
    finally:
        _anthropic_legacy_refresh_limit.reset(token)


def _repair_anthropic_legacy_record(k, batch, record):
    """Verify complete result evidence without replacing cached financial fields."""
    from spendguard.platform import iter_jsonl_records

    bid = batch["id"]
    try:
        if not batch.get("processing_status"):
            batch = _anthropic_get(f"{ANTHROPIC_BATCH_ENDPOINT}/{bid}", k)
        if batch.get("processing_status") != "ended":
            raise ValueError("provider batch has not ended")
        if not batch.get("results_url"):
            record["legacy_results_unavailable"] = f"legacy results unavailable: ended batch {bid} has no results URL"
            return None
        lines = list(iter_jsonl_records(_get_text(batch["results_url"], k)))
    except HTTPError as exc:
        if exc.code not in (HTTPStatus.NOT_FOUND, HTTPStatus.GONE):
            raise
        record["legacy_results_unavailable"] = f"legacy results unavailable: provider returned HTTP {exc.code} for batch {bid}"
        return None
    _, by_model, coverage, priced = _anthropic_cached_batch_usage(lines)
    succeeded = (batch.get("request_counts") or {}).get("succeeded")
    if not isinstance(succeeded, int) or isinstance(succeeded, bool) or succeeded < 0:
        raise ValueError("provider batch lacks a usable succeeded count")
    if coverage != succeeded or priced != coverage:
        unpriced_models = [model for model, usage in by_model.items() if usage.get("unpriced_results")]
        raise ValueError(f"legacy results incomplete: {succeeded} succeeded, {priced} received, {coverage} priced; "
                         f"unpriced models: {', '.join(unpriced_models) or 'none identified'}")
    # A provider result stream can be complete yet differ from the old cache.
    # In that case it cannot certify coverage of the recorded dollars.
    # Compare model identities and each token class retained by the cache.
    # Price fields are excluded because prices can change independently.
    # Older caches omitted some token classes; absent fields prove nothing.
    # Leave the record unresolved when any token evidence disagrees.
    # The succeeded count checks stream completeness; token totals check
    # whether that complete stream corresponds to this cached record.
    # A mismatch stays available for a later independent background retry.
    cached_models = record.get("by_model", {})
    if by_model.keys() != cached_models.keys() or any(
            by_model[model].get(field, 0) != usage.get(field, 0)
            for model, usage in cached_models.items() for field in ANTHROPIC_CACHED_USAGE_FIELDS if field in usage):
        # The caller records this mismatch as a gap without stopping other batches.
        raise ValueError("legacy results re-read does not match cached tokens")
    # The legacy cache already measured these dollars. Fresh result lines prove
    # coverage only; repricing them could rewrite the historical ledger.
    # Attach the provider counts separately so the audit can certify this batch.
    # Other legacy batches still retry independently under the background owner.
    # No financial field is replaced by the verification result.
    coverage_metadata = {key: batch.get(key) for key in ("id", "created_at", "processing_status", "request_counts")}
    record.update(priced_results=priced, coverage_priced_results=coverage,
                  unpriced_results=priced - coverage, coverage_batch_metadata=coverage_metadata)
    record.pop("legacy_refresh_attempted_at", None)
    return record, batch


def _refresh_anthropic_legacy_records(k, cache, batches, evidence, since, until):
    """Fairly retry a bounded number of old records, persisting each attempt."""
    limit = _anthropic_legacy_refresh_limit.get()
    if limit <= 0:
        return False
    pending = [(bid, record) for bid, record in cache.items()
               if "coverage_priced_results" not in record and not record.get("legacy_results_unavailable")]
    from .anthropic_coverage_evidence import _anthropic_coverage_placement
    from .openai_batch_completeness import _openai_batch_outside_period
    listed = {batch["id"]: batch for batch in batches}
    changed = False
    for bid, record in pending:
        batch = listed.get(bid, {})
        if batch.get("processing_status") == "ended" and not batch.get("results_url"):
            record["legacy_results_unavailable"] = f"legacy results unavailable: ended batch {bid} has no results URL"
            changed = True
    pending = [item for item in pending if not item[1].get("legacy_results_unavailable")]

    def anthropic_legacy_record_in_period(item):
        bid, record = item
        try:
            batch = listed.get(bid, {"id": bid, "created_at": record.get("created_at")})
            return not _openai_batch_outside_period(_anthropic_coverage_placement(batch), since, until)
        except ValueError:
            return False

    pending.sort(key=lambda item: (not anthropic_legacy_record_in_period(item), item[1].get("legacy_refresh_attempted_at", ""),
                                   (listed.get(item[0]) or item[1]).get("created_at") or ""))
    for bid, record in pending[:limit]:
        record["legacy_refresh_attempted_at"] = datetime.now(timezone.utc).isoformat()
        changed = True
        batch = listed.get(bid, {"id": bid})
        try:
            repaired = _repair_anthropic_legacy_record(k, batch, record)
        except Exception as exc:
            evidence["failures"][bid] = str(exc)
            continue
        if repaired is not None:
            cache[bid], fetched_batch = repaired
            if bid not in listed:
                batches.append(fetched_batch)
    evidence["legacy_in_period_remaining"] = sum(
        1 for item in pending if anthropic_legacy_record_in_period(item) and "coverage_priced_results" not in item[1]
        and not item[1].get("legacy_results_unavailable"))
    return changed


def refresh_cache(k, cache, strict_fetch=False, since=None, until=None):
    """Fetch uncached ended batches once and retain their pricing evidence.

    Per-model amounts preserve the historical calculation for older consumers.
    Coverage counts separately record usable and unusable results so later audits
    can compare them with the provider's final succeeded count without fetching
    results again. Background sync can additionally repair a bounded number of
    legacy records; other callers leave those records untouched. A failed new
    download is retained for the current audit; strict fetch still raises.

    Results are JSONL: malformed lines and results without messages are skipped
    by the existing dollar calculation. The audit detects a shortfall against
    succeeded requests even when those lines cannot be parsed. Cache entries
    with an unknown model keep their historical per-model dollar value while
    the additional coverage count marks them as having no usable price.
    """
    from spendguard.platform import iter_jsonl_records

    # Retain the actual list, cache and download errors for the current audit.
    # The list is already required by the existing refresh; coverage reuses it.
    # This introduces no additional request to the provider. An in-progress batch
    # is not downloaded because its succeeded count is not final. Existing cache
    # entries are repaired separately only inside the background sync scope.
    # The context variable isolates concurrent reconciliations; callers that do not
    # request evidence still refresh the cache using the same provider reads.
    from ...store.call_corpus import resolve_call_timestamp_contract
    from .anthropic_coverage_evidence import anthropic_coverage_capture
    batches = list_batches(k)
    evidence = anthropic_coverage_capture.get({})
    evidence.update(batches=batches, cache=cache, failures={})
    new, upgraded = 0, False
    timestamp_contract = resolve_call_timestamp_contract()
    # A refresh may repair old records without discovering any new batches.
    # Persist either kind of change, while retaining the return value's
    # original meaning: the number of newly downloaded batch results.
    for b in batches:
        bid = b["id"]
        if bid in cache:
            # The list response repairs old records without refetching results.
            # Keep the historical day, cost, and per-model totals untouched.
            # Missing creation times remain day-only; an existing instant wins.
            # Canonicalization matches new cache records and the backfill writer.
            # The daily cost report continues reading the preserved day field.
            key = timestamp_contract.CALL_CREATION_INSTANT_CACHE_KEY
            if not cache[bid].get(key) and b.get("created_at"):
                cache[bid][key] = timestamp_contract.canonicalize_call_creation_instant(b["created_at"])
                upgraded = True
            continue
        if b.get("processing_status") != "ended" or not b.get("results_url"):
            continue
        try:
            # RESULTS ARE JSONL, NOT JSON — parsed-JSON _get would raise on the second line. Same transport
            # (timeout + SSL context + closed socket), different content type.
            lines = list(iter_jsonl_records(_get_text(b["results_url"], k)))
        except Exception as e:
            # Strict callers need the fetch failure; ordinary reconciliation
            # keeps the remaining batches usable and leaves this one uncached.
            if strict_fetch:
                raise
            evidence["failures"][bid] = str(e)
            print(f"  skip {bid}: {e}", flush=True)
            continue
        cost, by_model, coverage_priced_results, priced_results = _anthropic_cached_batch_usage(lines)
        # Daily reports use the UTC day; backfill needs the same batch's full creation instant.
        cache[bid] = timestamp_contract.creation_cache_record(
            b["created_at"], cost, by_model)
        cache[bid].update(priced_results=priced_results, coverage_priced_results=coverage_priced_results,
                          unpriced_results=priced_results - coverage_priced_results)
        new += 1
        if new % 25 == 0:
            print(f"  ...cached {new} new batches", flush=True)
    upgraded |= _refresh_anthropic_legacy_records(k, cache, batches, evidence, since, until)
    listed_ids = {batch["id"] for batch in batches}
    batches.extend(record["coverage_batch_metadata"] for bid, record in cache.items()
                   if bid not in listed_ids and record.get("coverage_batch_metadata"))
    if new or upgraded:
        os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
        # The results this summarizes are DOWNLOADED — losing the cache means re-fetching every batch
        # body to rebuild it. Atomic, with a `~` copy of the last good one.
        from ... import config
        config.update_json(CACHE_PATH, lambda _d: cache)
    return new


def cost_by_day(since=None, strict_fetch=False, until=None):
    """Returns (by_day:{date:$}, by_model:{model:$}). Refreshes cache first."""
    k = _anthropic_key()
    if os.path.exists(CACHE_PATH):
        with open(CACHE_PATH) as _fh:                 # closed deterministically (was a leaked handle)
            cache = json.load(_fh)
    else:
        cache = {}
    refresh_cache(k, cache, since=since, until=until, **({"strict_fetch": True} if strict_fetch else {}))
    by_day, by_model = {}, {}
    for bid, rec in cache.items():
        d = rec["created_at"]
        if since and d < since:
            continue
        # RE-PRICE from stored token sums every call (so a price fix in pricing.py corrects history without
        # re-downloading), now CACHE-AWARE via _price_tokens: new records carry the cache-read/creation breakdown
        # and are priced at their own rates; legacy records (pre-breakdown) have only in/out, so their cache
        # tokens read as 0 — no worse than the old in/out-only reprice, and new spend is now priced correctly.
        for mdl, mm in rec.get("by_model", {}).items():
            c = _price_tokens(mdl, mm.get("in", 0), mm.get("cread", 0), mm.get("ccreate", 0), mm.get("out", 0))
            by_day[d] = by_day.get(d, 0.0) + c
            by_model[mdl] = by_model.get(mdl, 0.0) + c
    return by_day, by_model


def main():
    ap = argparse.ArgumentParser()
    add_registered_cli_argument(ap, 'reconcile/reconcile_anthropic.main/ap/--since')
    ap.add_argument("--by-day", action="store_true")
    a = ap.parse_args()
    by_day, by_model = cost_by_day(a.since)
    print(f"# Anthropic (Claude) BATCH spend — priced via pricing.py {pricing.PRICING_VERIFIED}")
    if a.since:
        print(f"# since {a.since} (UTC)")
    for mdl, c in sorted(by_model.items(), key=lambda x: -x[1]):
        print(f"  {mdl:<22} ${c:,.2f}")
    print(f"  {'TOTAL (batch only)':<22} ${sum(by_day.values()):,.2f}")
    print("  NOTE: real-time Claude calls NOT included (needs Admin cost_report key).")
    if UNKNOWN_MODELS:
        print("  WARN models missing from pricing.py (priced $0 — add them): "
              + ", ".join(f"{m}×{n}" for m, n in UNKNOWN_MODELS.items()))
    if a.by_day:
        for d, amount in sorted(by_day.items()):
            print(f"    {d}  ${amount:,.2f}")


if __name__ == "__main__":
    main()
