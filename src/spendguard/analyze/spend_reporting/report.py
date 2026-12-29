"""Unified LLM + Remote Compute spend report — OpenAI (gpt-5.5 etc.) + Anthropic (Opus 4.8 etc.) + vast.ai GPU.

Reports DAILY / WEEKLY / MONTHLY billed batch spend per provider, an LLM subtotal, remote-compute (vast.ai GPU)
spend, and a grand total — priced via canonical pricing.py. Message-ready for the scheduled monitor.
ZERO paid calls (batch metadata + result GETs + vast.ai instance GETs only).

  python scripts/spend_report.py
  python scripts/spend_report.py --alert-threshold 150   # adds an ALERT line if TODAY total (LLM+compute) > $150

Scope: BATCH spend both providers + GPU consumption from currently-visible vast.ai instances. Real-time LLM spend
(e.g. Opus LOINC judge) needs an Admin key — noted in output; destroyed GPU instances aren't per-instance billed.
"""

from ...capability_cli_parsing import add_registered_cli_argument
import sys, argparse, datetime
from collections import defaultdict

from ... import config, pricing
from ... import reconcile_openai
from ...reconcile_openai import load_key, fetch_batches, day as oai_day
from ... import reconcile_anthropic as anth

# One monthly pull may legitimately span several sequential HTTP requests. Four OpenAI request-timeout units
# allow 120s: enough for Anthropic's 90s per-request timeout plus margin, GPU's 20s timeout, and the observed
# ~22s + 6s + 15s typical pulls, while still putting a finite wall-clock backstop around unbounded pagination.
REPORT_SOURCE_FETCH_SEQUENTIAL_TIMEOUT_ALLOWANCE = 4
REPORT_SOURCE_FETCH_DEADLINE_S = (
    reconcile_openai.BATCH_HTTP_TIMEOUT_S * REPORT_SOURCE_FETCH_SEQUENTIAL_TIMEOUT_ALLOWANCE
)
REPORT_SOURCE_FETCH_WORKER_COUNT = 3
def openai_by_day(since=None, batches=None):
    """{day: $} of OpenAI batch spend + a pending-request count. `since` (YYYY-MM-DD) page-bounds the underlying
    /batches pull to the window the caller needs (the report only shows today/7d/month) — a huge saving vs pulling
    all history, with identical window sums (callers sum by day)."""
    by_day = defaultdict(float)
    pending = 0
    # An explicit inventory includes the empty inventory: it must never trigger another provider listing.
    # Keeping this snapshot shared ensures the billed totals and period audit observe the same batches.
    for b in fetch_batches(load_key(), since=since) if batches is None else batches:
        status = b.get("status")
        if status in ("in_progress", "finalizing", "validating"):
            # request_counts / total are read defensively: one malformed batch dict must not take the whole
            # billing report down. The cost path already degrades gracefully (cost_or_unpriced); the pending
            # counter shouldn't be the one hard key-access that aborts it.
            pending += (b.get("request_counts") or {}).get("total", 0) or 0
            continue
        if status not in ("completed", "cancelled"):
            continue
        u = b.get("usage") or {}
        it, ot = u.get("input_tokens", 0), u.get("output_tokens", 0)
        if not it and not ot:
            continue
        # AN UNPRICED MODEL TOOK THE ENTIRE REPORT DOWN. batch_cost raises KeyError for a model with no card,
        # and the Anthropic path two functions away had degraded gracefully since day one — the OpenAI copy
        # simply never grew the guard. Unpriced contributes 0 and is NAMED, never silently absorbed.
        c = pricing.cost_or_unpriced(b.get("model"), it, ot,
                                     (u.get("input_tokens_details") or {}).get("cached_tokens", 0))
        by_day[oai_day(b)] += c
    return by_day, pending


def gpu_by_day(since):
    """{day: $} of vast.ai GPU consumption from currently-visible instances (per-day split), for the report's
    Remote-Compute row. Free (instance GETs). Returns ({}, note) on any vast.ai error so the report still renders.
    NB: destroyed instances aren't per-instance billed by vast.ai → this is current-instance consumption, not the
    account top-up total (which is lumpy + cross-org on a shared account)."""
    import datetime
    try:
        from ... import resources
        since_ts = datetime.datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc).timestamp()
        bd = defaultdict(float)
        for r in resources.vast_gpu_accounting_rows_by_day(since_ts=since_ts):
            bd[r["day"]] += r["cost"]
        return dict(bd), None
    except Exception as e:
        return {}, str(e)[:80]


def admin_billed_realtime_total(since=None):
    """AUTHORITATIVE realtime LLM $ (OpenAI + Anthropic) via the providers' ADMIN USAGE APIs, priced by pricing.py
    (cache-discounted; usage×pricing — the cost APIs are unreliable). DEV-ONLY cross-check: needs OPENAI_ADMIN_KEY /
    ANTHROPIC_ADMIN_KEY. Returns the total $, or None if NEITHER admin key is set (the shipped client has none → its
    realtime is the gate's inline true-up, verified by `spendguard coverage`, not a provider call). Realtime is split
    out via OpenAI's per-row `batch` flag and Anthropic's `service_tier`."""
    import datetime as _dt, json as _j, urllib.request as _u, urllib.parse as _p
    from ...config import api_key
    from ...pricing import realtime_cost
    from ...resources import _norm_model
    since = since or config.month_start_utc()
    total, any_key = 0.0, False

    def _paged(url, headers):
        out, page = [], None
        for _ in range(60):
            u = url + ("&page=" + _p.quote(page) if page else "")
            with _u.urlopen(_u.Request(u, headers=headers), timeout=90) as r:
                d = _j.loads(r.read())
            out += d.get("data", [])
            if d.get("has_more") and d.get("next_page"):
                page = d["next_page"]
            else:
                break
        return out

    ok = api_key("OPENAI_ADMIN_KEY")
    if ok:
        any_key = True
        try:
            start = int(_dt.datetime.fromisoformat(since + "T00:00:00+00:00").timestamp())
            url = "https://api.openai.com/v1/organization/usage/completions?" + _p.urlencode(
                [("start_time", start), ("bucket_width", "1d"), ("limit", "31"), ("group_by[]", "model"), ("group_by[]", "batch")])
            for b in _paged(url, {"Authorization": "Bearer " + ok}):
                for rr in b.get("results", []):
                    if rr.get("batch"):
                        continue
                    try:
                        total += realtime_cost(_norm_model(rr.get("model") or ""), int(rr.get("input_tokens") or 0),
                                               int(rr.get("output_tokens") or 0), cached_in_tok=int(rr.get("input_cached_tokens") or 0))
                    except Exception:
                        pass
        except Exception:
            pass

    ak = api_key("ANTHROPIC_ADMIN_KEY")
    if ak:
        any_key = True
        try:
            url = "https://api.anthropic.com/v1/organizations/usage_report/messages?" + _p.urlencode(
                [("starting_at", since + "T00:00:00Z"), ("bucket_width", "1d"), ("limit", "31"), ("group_by[]", "model"), ("group_by[]", "service_tier")])
            for b in _paged(url, {"x-api-key": ak, "anthropic-version": "2023-06-01"}):
                for rr in b.get("results", []):
                    if "batch" in (rr.get("service_tier") or "").lower():
                        continue
                    try:
                        total += realtime_cost(_norm_model(rr.get("model") or ""),
                                               int(rr.get("uncached_input_tokens") or rr.get("input_tokens") or 0),
                                               int(rr.get("output_tokens") or 0), cached_in_tok=int(rr.get("cache_read_input_tokens") or 0))
                    except Exception:
                        pass
        except Exception:
            pass
    return round(total, 2) if any_key else None


def windows(today):
    month_start = today.replace(day=1).strftime("%Y-%m-%d")
    week_start = (today - datetime.timedelta(days=6)).strftime("%Y-%m-%d")
    tstr = today.strftime("%Y-%m-%d")
    return tstr, week_start, month_start


def sum_window(by_day, lo, hi=None):
    return sum(v for d, v in by_day.items() if d >= lo and (hi is None or d <= hi))


def build_rows(oai, an, rt, gpu, tstr, week_start, month_start):
    """PURE transform: assemble the report's (name, today, 7d, month) rows + the LLM subtotal + the grand TOTAL
    from the already-fetched per-source by-day maps. No network, no printing — so the report's arithmetic (the
    subtotal/total roll-up) is unit-testable on its own. The fetch (openai_by_day/cost_by_day/gpu_by_day) and the
    load (printing in _run) stay at the I/O edges; this is the map/reduce middle. Returns the ordered row list;
    the last entry is the grand total the alert threshold tracks."""
    def row(name, bd):
        return (name, sum_window(bd, tstr), sum_window(bd, week_start), sum_window(bd, month_start))
    r_oai = row("OpenAI batch (gpt-5.5)", oai)
    r_an = row("Anthropic batch (Opus)", an)
    r_rt = row("Real-time (gate-logged)", rt)
    llm_sub = ("LLM subtotal", r_oai[1] + r_an[1] + r_rt[1], r_oai[2] + r_an[2] + r_rt[2], r_oai[3] + r_an[3] + r_rt[3])
    r_gpu = row("Remote compute (vast.ai GPU)", gpu)
    total = ("TOTAL (LLM + compute)", llm_sub[1] + r_gpu[1], llm_sub[2] + r_gpu[2], llm_sub[3] + r_gpu[3])
    return [r_oai, r_an, r_rt, llm_sub, r_gpu, total]


class _WatchdogFired(RuntimeError):
    """The --max-seconds wall-clock watchdog tripped — the run was aborted mid-flight (a hung/looping phase).
    A backstop OVER the bounded provider fetches: even if a new unbounded path slips in, a scheduled run can
    never pin CPU for 25 minutes again — it exits non-zero within the wall-clock budget."""


def _install_watchdog(max_seconds):
    """Arm a wall-clock watchdog that raises _WatchdogFired in the main thread after `max_seconds`, then RETURN a
    cancel() callable (always invoke it in a finally). No-op when max_seconds is falsy or SIGALRM is unavailable
    (non-Unix) — the bounded fetch is the primary guard; this is the belt-and-suspenders wall-clock bound."""
    import signal
    if not max_seconds or not hasattr(signal, "SIGALRM"):
        return lambda: None

    def _raise_watchdog(_signum, _frame):
        raise _WatchdogFired(f"spend report exceeded --max-seconds={max_seconds:g}s watchdog — aborted "
                             f"(a phase is hung or looping; the bounded provider fetch is meant to prevent this)")

    prev = signal.signal(signal.SIGALRM, _raise_watchdog)
    signal.setitimer(signal.ITIMER_REAL, float(max_seconds))

    def _cancel():
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, prev)
    return _cancel


def main():
    ap = argparse.ArgumentParser()
    add_registered_cli_argument(ap, 'report/report.main/ap/--alert-threshold', type=float)
    add_registered_cli_argument(ap, 'report/report.main/ap/--email')
    add_registered_cli_argument(ap, 'report/report.main/ap/--email-to')
    add_registered_cli_argument(ap, 'report/report.main/ap/--max-seconds', type=float)
    a = ap.parse_args()
    return produce_periodic_spend_report(**vars(a))


def produce_periodic_spend_report(*, alert_threshold: float | None = None, email: bool = False, email_to: str | None = None, max_seconds: float | None = None) -> int:
    """Execute the existing main operation with typed inputs; surface schemas document the contract."""
    from types import SimpleNamespace
    a = SimpleNamespace(alert_threshold=alert_threshold, email=email, email_to=email_to, max_seconds=max_seconds)

    import io; from ...interface import route_capability_thread_streams
    buf = io.StringIO()
    cancel_watchdog = _install_watchdog(a.max_seconds)
    try:
        with route_capability_thread_streams(buf, None):
            rc = generate_report(a)
    except _WatchdogFired as w:
        print(buf.getvalue(), end="")                     # emit whatever completed before the abort
        print(f"\n*** {w} ***")
        return 3
    finally:
        cancel_watchdog()
    text = buf.getvalue()
    print(text, end="")
    if a.email:
        from ... import notify
        email_configuration = config.email_config()
        if not notify.is_configured(email_configuration):
            print("  email not configured — skipping (set up a sender: see README → 'Email the report')")
        else:
            stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
            subj = f"LLM and Remote Compute spend report — {stamp}" + ("  ⚠️ ALERT" if rc == 2 else "")
            try:
                to = notify.send_email(
                    subj, text, config.ssl_context(), to=a.email_to, cfg=email_configuration)
                print(f"  (emailed to {to})")
            except Exception as e:
                print(f"  EMAIL FAILED: {e}")
    # roll up to the team/org server if connected + due (respects saas.sync_interval; safe no-op otherwise)
    try:
        from ...egress import saas_accessors
        if saas_accessors.resolve_ready()[0]:
            print(f"  saas sync: {saas_accessors.resolve_sync(if_due=True)}")
    except Exception:
        pass
    return rc


def _fetch_sources_concurrently(month_start):
    """Run the report's three INDEPENDENT provider pulls at once (they share no state) and return their results as
    (oai, pending, an, an_models, gpu, gpu_err). A whole-collector deadline bounds pagination and wedged pulls;
    otherwise wall-clock becomes the slowest single pull instead of the sum.
    Error semantics are preserved exactly: the batch pulls re-raise on failure (as the sequential version did, so a
    missing key still fails the report loudly), while gpu_by_day already returns its own ({}, note) on any error."""
    import concurrent.futures as cf
    import time
    from spendguard.store.configuration import new_package_exit_bounded_executor

    # The ONE package pool factory: exit-bounded workers the interpreter never joins at
    # shutdown, stopped by the package exit coordinator inside the shared exit grace.
    ex = new_package_exit_bounded_executor(max_workers=REPORT_SOURCE_FETCH_WORKER_COUNT, thread_name_prefix="sg-report")
    completed_normally = False
    try:
        f_oai = ex.submit(openai_by_day, since=month_start)      # page-bound to the window (was all-history)
        f_an = ex.submit(anth.cost_by_day, since=month_start)    # this month onward; cache-backed + incremental
        f_gpu = ex.submit(gpu_by_day, month_start)               # vast.ai instance GETs (free); returns ({}, err) on failure
        source_futures = {
            "OpenAI": f_oai,
            "Anthropic": f_an,
            "GPU": f_gpu,
        }
        deadline = time.monotonic() + REPORT_SOURCE_FETCH_DEADLINE_S

        def result_with_collector_deadline(source_future):
            remaining_s = max(0.0, deadline - time.monotonic())
            return source_future.result(timeout=remaining_s)

        try:
            oai, pending = result_with_collector_deadline(f_oai)  # real pull errors re-raise unchanged
            an, an_models = result_with_collector_deadline(f_an)
            gpu, gpu_err = result_with_collector_deadline(f_gpu)
        except cf.TimeoutError as timeout_error:
            hung_sources = ", ".join(
                source_name for source_name, source_future in source_futures.items() if not source_future.done()
            )
            raise _WatchdogFired(
                f"spend report source fetch exceeded {REPORT_SOURCE_FETCH_DEADLINE_S:g}s collector deadline; "
                f"hung source(s): {hung_sources}"
            ) from timeout_error
        completed_normally = True
        return oai, pending, an, an_models, gpu, gpu_err
    finally:
        # Python cannot preempt a running thread. Non-blocking shutdown guarantees the collector can abort without
        # re-joining a wedged pull; the normal path still drains the pool fully.
        ex.shutdown(wait=completed_normally, cancel_futures=not completed_normally)


def generate_report(a):
    today = datetime.datetime.now(datetime.timezone.utc).date()
    tstr, week_start, month_start = windows(today)

    # The THREE provider pulls (OpenAI batches, Anthropic batches, vast.ai GPU) are independent I/O — run them
    # concurrently so the wall-clock is the SLOWEST single pull, not their sum (~22+6+15s back-to-back → ~max).
    oai, pending, an, an_models, gpu, gpu_err = _fetch_sources_concurrently(month_start)
    import spendguard.manage.admission.admission_accessors as gate
    rt, _rt_models = gate.resolve_realtime_by_day(since=month_start)  # real-time spend the gate logged (local file — fast, kept inline)

    # transform (pure) → the report rows + grand total; the alert threshold tracks the last row (grand total).
    rows = build_rows(oai, an, rt, gpu, tstr, week_start, month_start)
    combined = rows[-1]

    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%MZ")
    print(f"LLM AND REMOTE COMPUTE SPEND REPORT — {stamp}  (priced via pricing.py {pricing.PRICING_VERIFIED})")
    print(f"{'source':<30}{'today':>11}{'last 7d':>12}{'month':>12}")
    for name, t, w, m in rows:
        if name == "Remote compute (vast.ai GPU)":
            print("  " + "-" * 61)                       # divider: LLM subtotal above, compute below
        print(f"{name:<30}{'$%.2f'%t:>11}{'$%.2f'%w:>12}{'$%.2f'%m:>12}")
    if gpu_err:
        print(f"  (remote compute: vast.ai unreachable — {gpu_err}; GPU shown as $0 this run)")
    else:
        print("  remote compute = consumption from currently-visible vast.ai instances (destroyed instances aren't per-instance billed).")
    if an_models:
        print("  Anthropic batch by model (month): " + ", ".join(f"{k.split('-')[1] if '-' in k else k}:${v:.0f}" for k, v in sorted(an_models.items(), key=lambda x: -x[1])))
    if pending:
        print(f"  ({pending:,} OpenAI requests in flight — not yet metered)")
    print("  NOTE: real-time = only calls made through the gate (this venv); other-host real-time still needs an Admin key.")
    mt, mw, mm = (gate.resolve_meta_spent_since(tstr), gate.resolve_meta_spent_since(week_start), gate.resolve_meta_spent_since(month_start))
    if mt or mw or mm:
        print(f"{'spendguard meta (advisor)':<30}{'$%.2f' % mt:>11}{'$%.2f' % mw:>12}{'$%.2f' % mm:>12}   (own cap; not in TOTAL)")
    _v, _days, _stale, _pending = pricing.freshness()
    if _stale:
        print(f"  ⚠️ PRICE TABLE STALE: verified {_v} ({_days}d ago). Re-verify vs {pricing.PRICING_SOURCE} and update prices.json (`spendguard check-prices`).")
    if anth.UNKNOWN_MODELS:
        print("  WARN Anthropic models missing from pricing.py (priced $0): "
              + ", ".join(f"{m}×{n}" for m, n in anth.UNKNOWN_MODELS.items()))

    # ── ledger leak check (provider billing vs what the gate recorded) ──
    print("  batch completeness: not evaluated — this report does not inventory all batches; run `spendguard saas reconcile`")
    # None = the check COULD NOT RUN. A swallowed failure must NEVER read as "no leak" ($0) — in a leak-detection
    # tool a failed provider/ledger read is UNKNOWN and must be surfaced, not silently treated as clean.
    leaked = None
    try:
        from ... import ledger_sync
        c = ledger_sync._compute(month_start)
        leaked = c["leak"]
        line = ledger_sync.leak_line(month_start)
        if line:
            print("  " + line)
    except Exception:
        print("  ⚠ leak check could not run (provider/ledger read failed) — leak status UNKNOWN, not $0")

    # ── daily anomaly check (the automated gut: both 2× P0s were "today looks about double") ──
    try:
        from ... import anomaly
        for ln in anomaly.lines({"OpenAI batch": oai, "Anthropic batch": an,
                                 "Real-time": rt, "Remote compute (GPU)": gpu}, tstr):
            print(ln)
    except Exception:
        print("  ⚠ anomaly check could not run — status UNKNOWN, not clean")

    # ── realized efficiency (measured) + auto-fresh learnings (caged, cadence-gated) ──
    try:
        from ... import realized as _realized
        rres = _realized.sync_to_guarded()
        if rres.get("synced_usd"):
            print(f"  realized efficiency: ${rres['synced_usd']:,.2f} newly measured across {rres['intents']} intent(s) → guarded(source=realized)")
    except Exception:
        pass                                        # measurement must never break the report
    try:
        from ... import review as _review
        fres = _review.auto_fresh()
        if fres.get("ran"):
            print(f"  learnings auto-refreshed ({fres['mode']}) — caged under caps.meta")
    except Exception:
        pass
    try:
        from ... import calibrate as _calibrate
        pres = _calibrate.pair()                    # join logged job predictions to captured actuals
        if pres.get("paired"):
            print(f"  calibration: {pres['paired']} job prediction(s) paired to actuals → estimator sharpened")
        _calibrate.push_shared()                    # org loop: contribute stats up, pull the aggregate down
        fres2 = _calibrate.fetch_shared()           # (both no-ops when visibility=private / server lacks it)
        if fres2.get("cells"):
            print(f"  calibration: org prior refreshed ({fres2['cells']} shared cells) — estimates shrink toward the org")
    except Exception:
        pass

    # ── top learnings (the advisor's confidence-scored insights) ──
    try:
        from ... import learn
        ins = learn.insights(min_conf=0.7)
        if ins:
            print("\nTOP LEARNINGS (spendguard advisor):")
            for intent, lesson, src, conf, _ev in ins[:6]:
                print(f"  [{conf:.2f}] {lesson[:100]}")
            print("  (full: `spendguard insights list` · recommend: `spendguard optimize --intent <X>`)")
    except Exception:
        pass

    rc = 0
    if a.alert_threshold and combined[1] > a.alert_threshold:
        print(f"\n*** ALERT: today total (LLM + compute) ${combined[1]:,.2f} exceeds ${a.alert_threshold:,.0f}. "
              f"Check `spendguard reconcile openai|anthropic --by-day` + `spendguard resources`. ***")
        rc = 2
    # `is None`, not `or`. A threshold of 0 is a legitimate "alert me on ANY spend", and `or 1e9` turned
    # it into the OPPOSITE — 1e9*0.1 collapsed to max(1.0, 0.0), so the leak alert fired on every leak over
    # a dollar for a user who had asked for maximum sensitivity. The two readings of 0 point in exactly
    # opposite directions, which is the worst case for a silent coercion.
    _alert = a.alert_threshold if a.alert_threshold is not None else 1e9
    if leaked is not None and leaked > max(1.0, _alert * 0.1):
        print(f"\n*** ALERT: ~${leaked:.2f} provider-billed batch is NOT in the local ledger (ungoverned). "
              f"Run `spendguard reconcile-ledger`; install the gate on any repo/venv that's missing it. ***")
        rc = max(rc, 2)
    return rc


from . import spend_reporting_accessors as _spend_reporting_accessors

_spend_reporting_accessors.set_admin_billed_realtime_total_resolver(
    lambda *args, **kwargs: admin_billed_realtime_total(*args, **kwargs))
_spend_reporting_accessors.set_openai_by_day_resolver(lambda *args, **kwargs: openai_by_day(*args, **kwargs))


if __name__ == "__main__":
    sys.exit(main())
