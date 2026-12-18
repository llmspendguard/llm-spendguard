"""Reconcile the LOCAL gate ledger against the PROVIDER's actual billing — find leaks.

The gate's local SQLite ledger records what spendguard SAW (gated). The providers bill what actually
happened. Comparing them per day surfaces the thing that matters: **spend billed by the provider that the
gate never recorded** = ungoverned/leaked spend (calls from a non-gated venv/process/repo, or before the
local ledger existed). Provider batch usage is the ground truth (fetched free, no Admin key needed);
real-time spend isn't provider-visible without an Admin key, so it's shown local-only.

  spendguard reconcile-ledger            # this month
  spendguard reconcile-ledger --since 2026-06-01

LEAK (provider > local) = the important signal. Local > provider = estimate-over-actual / double-count.
"""

from ...capability_cli_parsing import add_registered_cli_argument
import argparse

from ... import config

RECONCILE_GAP_MONEY_PRECISION = 6
RECONCILE_GAP_REPORT_PRECISION = 2
RECONCILE_GAP_MIN_PROJECT_USD = 0.01
RECONCILE_GAP_MIN_DAY_USD = 0.005
LEAK_CACHE_STALE_AFTER_SECONDS = config.LEAK_CACHE_STALE_AFTER_SECONDS
LEAK_REFRESH_FAILURE_LOG_BASENAME = "leak-cache-refresh.log"
LEAK_REFRESH_FAILURE_LOG_MAX_BYTES = 5 * 1024 * 1024
LEAK_REFRESH_FAILURE_LOG_BACKUPS = 1


def reconciliation_anthropic_legacy_refresh_scope():
    """Bound legacy cache repair to the sync owner's reconciliation phase."""
    from .reconcile_anthropic import anthropic_legacy_refresh_scope
    return anthropic_legacy_refresh_scope()


def render_batch_completeness_status(verdict):
    from .batch_verdict_storage import render_stored_period_batch_verdict
    return render_stored_period_batch_verdict(verdict)


def _warn_fetch(provider, e):
    """A swallowed provider-fetch failure reads as $0 billed — the classic silent-partial-fetch trust bug. Make
    it visible so an empty result is distinguishable from a genuine zero (a caller trusting this total must know
    the pull FAILED, not that the provider billed nothing)."""
    try:
        from ... import config
        config.warn_once(f"[spendguard] provider batch fetch ({provider}) FAILED ({type(e).__name__}: "
                         f"{str(e)[:80]}) — its spend is MISSING from this reconcile, NOT $0")
    except Exception:
        pass


class LeakProviderFetchError(RuntimeError):
    """A provider pull failed, so no complete leak verdict exists."""

    def __init__(self, provider, reason):
        self.provider = provider
        super().__init__(f"{provider} provider fetch failed: {reason}")


def _provider_batch_by_day(since, batches=None):
    from ..spend_reporting import spend_reporting_accessors
    from . import reconcile_anthropic as anth
    prov = {}
    try:
        options = {"batches": batches} if batches is not None else {}
        oai, pending = spend_reporting_accessors.resolve_openai_by_day(
            since=since, **options)                                  # page-bound the pull to the window (was all-history)
    except Exception as e:
        raise LeakProviderFetchError("openai", e) from e
    try:
        an, _models = anth.cost_by_day(since=since, strict_fetch=True)
    except Exception as e:
        raise LeakProviderFetchError("anthropic", e) from e
    for d, v in list(oai.items()) + list(an.items()):
        if d >= since:
            prov[d] = prov.get(d, 0.0) + v
    return prov, pending


def _compute(since=None, read_budget=None):
    """Local-vs-provider batch reconciliation WITHOUT printing. Answers TWO questions that must NOT be conflated:
      • LEAK = provider batch truth that is NOT in the ledger AT ALL (neither gate-recorded NOR already reconciled/
        backfilled). This is the alarm — genuinely ungoverned spend — so it is measured vs local INCLUDING the
        backfill (the `(provider-batch)` reconciled rows ARE accounted; excluding them would re-flag a gap a prior
        reconcile already absorbed).
      • capture_rate = how much the gate recorded LIVE (excl backfill). A quality signal ("are we capturing at the
        source, or leaning on after-the-fact reconcile?"), NOT a leak.
    The batch window opens at the first batch row in the ledger (cutoff = ledger_start('batch')), NOT the global
    ledger_start: realtime started recording weeks before batch, so the global start would drag in pre-batch-recording
    history and mislabel it as a leak. Provider batch before the batch cutoff is pre-ledger (expected)."""
    import spendguard.manage.admission.admission_accessors as budget
    since = since or config.month_start_utc()
    prov, pending = _provider_batch_by_day(since)
    read_options = {"deadline_s": read_budget} if read_budget is not None else {}
    accounted = budget.resolve_by_day(kind="batch", since=since, exclude_reconciled=False, **read_options)    # gate-recorded + backfill = what the ledger accounts for
    gate_only = budget.resolve_by_day(kind="batch", since=since, exclude_reconciled=True, **read_options)     # what the gate captured LIVE (capture-rate signal)
    cutoff = budget.resolve_ledger_start("batch", **read_options) or budget.resolve_ledger_start(**read_options) or since
    post_p = sum(v for d, v in prov.items() if d >= cutoff)
    post_a = sum(v for d, v in accounted.items() if d >= cutoff)
    post_g = sum(v for d, v in gate_only.items() if d >= cutoff)
    pre_ledger = sum(v for d, v in prov.items() if d < cutoff)                         # provider batch before batch-recording existed
    # leak = NET account residual since the cutoff (provider truth not yet reconciled), NOT the sum of per-day positive
    # gaps: reconcile_into_ledger caps accounted ≤ provider at the TOTAL, then SPREADS the backfill across provider-usage
    # days — so per-day positive gaps are offset by over-recording on gate-record days (a day-spread artifact), and
    # summing them overstates the leak (the $507 vs the true $27). The net is what's genuinely unaccounted.
    leak = max(0.0, round(post_p - post_a, 2))
    # OVERHANG: the mirror of leak — the ledger claiming MORE than the provider billed. Until now nothing
    # measured this, so an invented $54.51 sat inside a check that reported "no material leak". Two causes,
    # and reconcile distinguishes them deterministically: (a) batch estimates recorded at the max_tokens
    # CEILING that have not been trued down yet — expected, and true_down nets them to actual; (b) numbers
    # that were never real. We report the size and name the action; what survives a reconcile is cause (b).
    overhang = max(0.0, round(post_a - post_p, 2))
    return dict(since=since, cutoff=cutoff, prov=prov, local_batch=accounted, gate_batch=gate_only, pre_ledger=pre_ledger,
                local_rt=budget.resolve_by_day(kind="realtime", since=since, **read_options), meta=budget.resolve_by_day(kind="meta", since=since, **read_options),
                pending=pending, post_p=post_p, post_l=post_a, post_g=post_g, leak=leak, overhang=overhang,
                coverage=(post_a / post_p * 100) if post_p else 100.0,
                capture_rate=(post_g / post_p * 100) if post_p else 100.0)


def _reconcile_all_time_period_explanation(audit, batches):
    if audit["complete"] or not audit.get("openai", {}).get("unaccounted"):
        return
    from .openai_batch_completeness import summarize_openai_batch_completeness
    current_start = config.month_start_utc()
    try:
        current, gap = summarize_openai_batch_completeness(batches, since=current_start)
    except Exception as exc:
        audit["period_explanation"] = f"Current reconcile period comparison not evaluated: {exc}"
        return
    if not current["unaccounted"] and gap["count"]:
        audit["period_explanation"] = (
            f"All-time incompleteness is solely a standing gap outside the reconcile period since {current_start}."
        )


def audit_completeness(since=None, until=None, batches=None, batch_fetch_error=None, provider_errors=None,
                       anthropic_batches=None, anthropic_failures=None, anthropic_cache=None):
    """Triple-check the batch reconciliation is COMPLETE (regular keys only). Enumerate EVERY provider batch;
    the only ones legitimately without usage are genuine zero-cost (0 completed requests). Any batch with
    completed requests but no usage is flagged UNACCOUNTED — surfaced, never silently dropped. complete=True
    iff every source succeeded and there are no unaccounted batches in the inclusive UTC period.
    Owner decision, 2026-12-11: out-of-period gaps remain visible with unknown cost.

    The batch placement day is the same provider UTC day used to place billed dollars.
    Both requested boundary days are inclusive, and either boundary may be omitted.
    With neither boundary, the audit covers all time and every unknown batch blocks
    completeness. Unknown batches outside a bounded period do not block that period:
    their aggregate remains a standing gap with unknown cost, not a zero-dollar row.
    Counts, date extrema, endpoints and models describe that aggregate without adding
    its unknown cost to any provider total. The batch list is fetched only once.

    A failed provider audit cannot establish either completeness or the standing gap.
    It is recorded as an error, with the gap explicitly marked not evaluated. This
    differs from a successful audit that finds no out-of-period unaccounted batches.
    Anthropic's existing cache check remains independent of OpenAI's batch audit.
    """
    audit = {"period": {"since": since, "until": until}, "period_label": since or until or "all time"}
    try:
        from .reconcile_openai import load_key, fetch_batches
        from .openai_batch_completeness import (UnplaceableOpenAIBatches, normalize_openai_batch_creation_times,
                                                summarize_openai_batch_completeness)
        if batch_fetch_error is not None:
            raise batch_fetch_error
        batches = normalize_openai_batch_creation_times(list(fetch_batches(load_key()) if batches is None else batches))
        audit["openai"], audit["standing_gap"] = summarize_openai_batch_completeness(batches, since, until)
    except UnplaceableOpenAIBatches as e:
        audit["openai"] = {"error": str(e)}
        audit["standing_gap"] = {"status": "not evaluated"}
    except Exception as e:
        audit["openai"] = {"error": str(e)}
        audit["standing_gap"] = {"status": "not evaluated"}
    cache = {}
    try:
        import json
        import os
        from . import reconcile_anthropic as ra
        cache = {}
        if os.path.exists(ra.CACHE_PATH):
            with open(ra.CACHE_PATH) as _fh:          # closed deterministically
                cache = json.load(_fh)
        audit["anthropic"] = dict(batches=len(cache), counted_usd=round(sum(r.get("cost", 0) for r in cache.values()), 2))
    except Exception as e:
        audit["anthropic"] = {"error": str(e)}
    for source, reason in (provider_errors or {}).items():
        if source in ("openai", "anthropic"):
            audit[source] = {"error": str(reason)}
            if source == "openai":
                audit["standing_gap"] = {"status": "not evaluated", "reason": str(reason)}
    audit["unaccounted_reasons"] = {batch_id: "no usable usage" for batch_id in audit["openai"].get("unaccounted", [])}
    import datetime
    audit["providers_evaluated"] = {
        "openai": ({"status": "not evaluated", "reason": audit["openai"]["error"]}
                   if "error" in audit["openai"] else {"status": "evaluated"}),
        "anthropic": {"status": "not evaluated", "reason": str((provider_errors or {}).get("anthropic", "no Anthropic batch audit exists"))},
    }
    audit["complete"] = (audit["providers_evaluated"]["openai"]["status"] == "evaluated"
                         and "error" not in audit["anthropic"] and not audit["openai"].get("unaccounted"))
    from .anthropic_coverage_evidence import apply_anthropic_coverage_audit
    apply_anthropic_coverage_audit(audit, anthropic_batches, cache if anthropic_cache is None else anthropic_cache,
                                   anthropic_failures, since, until)
    if since is None and until is None and "error" not in audit["openai"]:
        _reconcile_all_time_period_explanation(audit, batches)
    if any(item["status"] == "evaluated" for item in audit["providers_evaluated"].values()):
        judged = {**audit, "judged_at": datetime.datetime.now(datetime.timezone.utc).isoformat()}
        from .batch_verdict_storage import _store_batch_audit_verdict
        _store_batch_audit_verdict(judged)

    return audit


def cached_batch_verdict():
    from .batch_verdict_storage import read_cached_batch_verdict
    return read_cached_batch_verdict()


def true_down(since=None, billed_rows=None):
    """ESTIMATE→ACTUAL true-down: bring the gate's PRE-SUBMIT batch estimate rows down to the provider-BILLED
    actuals. The gate records a batch's cost when it is submitted (the batch id does not exist yet, so estimate
    rows carry no batch id — structural, see gate._decide_and_account); the provider later bills the actual token
    usage per batch. This nets the two per (provider, model): billed = Σ per-batch actuals (both providers, from
    the reconcile caches via backfill's per-batch rows — grounded in batch ids on the ACTUALS side), and the
    over-estimate Δ = max(0, estimates − billed) is written as NEGATIVE correction rows spread across the estimate
    cells (project × day) proportionally. Under-estimates are NOT touched here — provider>recorded is the gap
    machinery's job (two one-way valves that meet at billed truth).

    Correction rows carry the REAL model + the true-down conv_id sentinel; original estimate rows are NEVER
    mutated (forensic: the ledger keeps what we thought AND what it billed; by_dims nets them for the push).
    Idempotent: the window's corrections are cleared + rebuilt from current billed truth each run, so a re-run is
    a no-op and an IN-FLIGHT batch (estimate recorded, not yet billed) that trues down today self-heals tomorrow
    when its actuals land. A provider whose billed fetch FAILED is skipped entirely — unknown must never read as
    $0 billed, or real estimates would be zeroed. REALTIME is untouched on purpose: gate realtime rows already
    record ACTUAL tokens at call time (the inline true-up), and without an admin key there are no per-call
    provider actuals to true down to.

    `billed_rows` = {"openai": [(prov, model, cost, in, out, day, batch_id), ...] | None, "anthropic": ...};
    None/absent = fetch that provider here (None after a failed fetch = skip). Returns the correction summary."""
    import spendguard.manage.admission.admission_accessors as budget
    since = since or config.month_start_utc()
    if billed_rows is None:
        billed_rows = {}
        from ... import backfill
        for prov_name, fetch in (("openai", lambda: backfill._openai_rows()),
                                 ("anthropic", lambda: backfill._anthropic_rows())):
            try:
                billed_rows[prov_name] = fetch()
            except Exception:
                billed_rows[prov_name] = None
    # Failed billed fetches fall back to the gate estimate: clear their stale
    # corrections but never rebuild against unknown billing. Unreadable ledger
    # providers are different: preserve their corrections because the estimate
    # base cannot be established. Neither failure suppresses readable siblings.
    _failed = [p for p, rows in billed_rows.items() if rows is None]
    if _failed:
        import sys as _sys
        _sys.stderr.write(f"[ledger_sync] WARN billed fetch failed for {', '.join(_failed)} — no true-down "
                          f"is written for them, so their rows stand at the gate ESTIMATE for this window.\n")
    # JOIN on the NORMALIZED model: gate estimate rows record the id the caller submitted (often the dated snapshot,
    # e.g. claude-haiku-4-5-20251001) while the billed caches key the base name — an exact-string join misses those,
    # trues real billed spend to $0 and dumps it on the gap machinery (right total, degraded attribution). The
    # correction ROW still carries the cell's ORIGINAL model so by_dims nets it against the very rows it corrects.
    from ... import pricing

    def _join_model(m):
        try:
            return pricing.normalize(m or "?")
        except Exception:
            return m or "?"
    billed = {}                                          # (provider, normalized model) -> billed $ in the window
    billed_incomplete = set()                            # (prov, model) carrying an UNPRICED batch → its billed $ is UNKNOWN
    skipped_providers = []                               # providers whose billed truth is UNAVAILABLE (fetch failed) — NAMED
    for prov_name, rows in billed_rows.items():
        if rows is None:
            skipped_providers.append(prov_name)          # billed truth unavailable for this provider → never true down (traced)
            continue
        for _p, model, cost, _it, _ot, day, _bid in rows:
            if (day or "") < since:
                continue
            k = (prov_name, _join_model(model))
            if cost is None:
                # an UNPRICED batch: its $ is UNKNOWN, NOT $0. `float(cost or 0)` would add 0, UNDERSTATING the billed
                # total for this model → an INFLATED est−billed delta → a too-large (wrong) true-down correction. Mark
                # the key incomplete and skip the correction for it below (surfaced, never a silent $0).
                billed_incomplete.add(k)
                continue
            billed[k] = billed.get(k, 0.0) + float(cost)
    from .reconcile_estimate_stage import stage_reconcile_estimate_cells
    trued, by_model = 0.0, {}
    with stage_reconcile_estimate_cells(since, budget._TRUE_DOWN_CONV, _join_model) as (staged, read_gaps):
        estimate_incomplete = set(staged.execute("SELECT DISTINCT provider,joined FROM cells WHERE amount IS NULL"))
        billed_incomplete.update(estimate_incomplete)
        for prov_name, jmodel, total in staged.execute(
                "SELECT provider,joined,dec_sum(amount) FROM cells GROUP BY provider,joined"):
            if billed_rows.get(prov_name) is None or (prov_name, jmodel) in billed_incomplete:
                continue
            est_total = float(total)
            delta = est_total - billed.get((prov_name, jmodel), 0.0)
            if delta <= 0.01 or est_total <= 0:
                continue
            for proj, m2, day, amount in staged.execute(
                    "SELECT project,model,day,dec_sum(amount) FROM cells WHERE provider IS ? AND joined=? "
                    "GROUP BY project,model,day", (prov_name, jmodel)):
                value = float(amount)
                if value <= 0:
                    continue
                share = delta * (value / est_total)
                if share > 0.005:
                    staged.execute("INSERT INTO corrections VALUES(?,?,?,?,?)",
                                   (proj or "unattributed", prov_name, m2 or "?", day, round(share, 6)))
            trued += delta
            by_model[f"{prov_name}:{jmodel}"] = round(delta, 2)
        # All reads/calculations finish before the snapshot and destructive clear.
        staged.commit()
        from ...ledger import SpendLedger, ledger_posting_metadata, live_dedup_key
        from ...manage.admission import (capture_true_down_rows, persist_true_down_point,
                                       planned_true_down_audit_ids, scoped_true_down_dedup_key)
        from .reconcile_maintenance_owner import owned_reconcile_maintenance_connection
        true_down_posting = ledger_posting_metadata()
        # Snapshot before SQLite's writer transaction; backup must never wait on our own uncommitted writes.
        budget.resolve_snapshot_once("clear-true-down")
        with owned_reconcile_maintenance_connection() as correction_connection, budget.resolve__lock():
            correction_ledger = SpendLedger(owned_connection=correction_connection)
            with correction_ledger.bulk(commit_callback=correction_connection.commit_reconcile_maintenance_corrections):
                correction_connection.execute("BEGIN IMMEDIATE")
                providers = [p for p in billed_rows if p not in read_gaps]
                corrections = [(proj, provider, model, day, share, live_dedup_key(day + "T00:00:00+00:00:td"))
                               for proj, provider, model, day, share in staged.execute("SELECT * FROM corrections")]
                point = {"version": 1, "since": since, "providers": providers,
                         "columns": [r[1] for r in correction_connection.execute("PRAGMA table_info(spend_events)")],
                         "before": capture_true_down_rows(correction_ledger, since, providers),
                         "inserted_ids": [SpendLedger._evidence_id({"dedup_key": row[5]}) for row in corrections]}
                point["inserted_audit_ids"] = planned_true_down_audit_ids(
                    correction_ledger, len(point["before"]) + len(corrections))
                point_path = persist_true_down_point(point)
                budget.resolve_clear_readable_true_down(
                    since, providers=providers,
                    maintenance_ledger=correction_ledger)
                for proj, prov_name, model, day, share, key in corrections:
                    with scoped_true_down_dedup_key(key):
                        budget.resolve_record_true_down(day, prov_name, model, share, project=proj,
                                                maintenance_ledger=correction_ledger,
                                                posting_metadata=true_down_posting)
                point["after"] = capture_true_down_rows(correction_ledger, since, providers)
                persist_true_down_point(point, point_path)
        import logging
        logging.getLogger(__name__).info("true-down restore point: %s", point_path)
    return dict(since=since, trued_down=round(trued, 2), by_model=by_model, skipped=skipped_providers,
                restore_point=str(point_path),
                read_gaps=read_gaps,
                estimate_unpriced_incomplete=sorted("%s:%s" % k for k in estimate_incomplete),
                unpriced_incomplete=sorted("%s:%s" % k for k in billed_incomplete))   # UNKNOWN billed, not $0 — never trued down


def reconcile_into_ledger(since=None):
    """Make the LOCAL ledger reflect PROVIDER-billed batch truth, from BOTH sides: (1) true_down() nets the gate's
    batch ESTIMATE rows down to billed actuals (estimate bias / failed batches never billed), then (2) the
    per-(provider,day) GAP between provider billing and gate-recorded batch is written as attributed rows
    (provider > recorded = pre-ledger / ungated / ungoverned). Idempotent (rebuilds both). The gate-recorded
    spend stays attributed (project/user). Zero model spend (provider GETs are free). Returns a summary. This is
    what makes the ledger correct + the dashboard show the real total, and it rides the existing daily reconcile
    cadence — no separate scheduler."""
    import spendguard.manage.admission.admission_accessors as budget
    since = since or config.month_start_utc()
    # Only the account-OWNER connection reconciles the SHARED provider-account gap. A connected non-owner
    # (owns_account=false — e.g. one of several repos sharing one OpenAI/Anthropic account) must NOT claim it, or it
    # attributes OTHER repos' provider spend to its own project (the bug where vision-pipeline absorbed nlp-pipeline's
    # batch). Standalone / unconnected use (no saas.json) still reconciles fully — the whole account is genuinely theirs.
    try:
        from ...egress import saas_accessors as _saas_accessors
        _conn = _saas_accessors.resolve_saas_connection()
    except Exception:
        _conn = {}
    from . import reconcile                                 # shared reconcile core (same account-anchor guard as GPU)
    _ok, _why = reconcile.owner_ok(_conn)
    if not _ok:
        audit_completeness(since=since, batch_fetch_error=RuntimeError("not the account owner"),
                           provider_errors={"anthropic": "not the account owner"})
        return dict(since=since, period={"since": since, "until": None}, skipped=_why,
                    standing_gap={"status": "not evaluated", "reason": "not the account owner"},
                    batch_completeness="not evaluated in this run (not the account owner)",
                    provider_total=0.0, gate_attributed=0.0, ungoverned=0.0, gap_rows=0, gap_by_project={}, errors={})
    from .reconcile_gap_ownership import migrate_reconcile_gap_provider_ownership
    ownership = migrate_reconcile_gap_provider_ownership(since)
    prov = {}   # (provider, day) -> $ billed (truth)
    errors = {}   # NEVER silently undercount — a failed/partial provider fetch must be visible, not hidden
    batches = None
    try:
        from .reconcile_openai import load_key, fetch_batches
        batches = list(fetch_batches(load_key()))
        from ..spend_reporting import spend_reporting_accessors
        oai, _pending = spend_reporting_accessors.resolve_openai_by_day(batches=batches)
        for d, v in oai.items():
            if d >= since:
                prov[("openai", d)] = prov.get(("openai", d), 0.0) + float(v)
    except Exception as e:
        errors["openai"] = str(e)
    anthropic_evidence = {}
    try:
        from . import reconcile_anthropic as anth
        from .anthropic_coverage_evidence import capture_anthropic_evidence_from
        (an, _), anthropic_evidence = capture_anthropic_evidence_from(lambda: anth.cost_by_day(since=since), anthropic_evidence)
        for d, v in an.items():
            if d >= since:
                prov[("anthropic", d)] = prov.get(("anthropic", d), 0.0) + float(v)
    except Exception as e:
        errors["anthropic"] = str(e)
    # Per-batch billed actuals, fetched ONCE and shared by the true-down and the evidence-attribution loop below.
    # A failed side is None (skip-that-provider in true_down; the loop just sees no evidence rows) and lands in
    # `errors` — a partial fetch must be visible, never silently treated as $0 billed.
    from ... import backfill, conv
    _billed_rows = {}
    if "anthropic" not in errors and "cache" not in anthropic_evidence:
        errors["anthropic"] = "Anthropic reconciliation cache snapshot unavailable"
    for _prov_name, _fetch in (("openai", lambda: backfill._openai_rows(batches=batches) if batches is not None else None),
                               ("anthropic", lambda: backfill._anthropic_rows(cache=anthropic_evidence["cache"])
                                if "anthropic" not in errors else None)):
        try:
            _billed_rows[_prov_name] = _fetch()
        except Exception as e:
            _billed_rows[_prov_name] = None
            errors.setdefault(_prov_name, str(e))
    audit = audit_completeness(since=since, batches=batches, provider_errors=errors,
                               batch_fetch_error=RuntimeError(errors["openai"]) if batches is None else None,
                               **({"anthropic_batches": anthropic_evidence.get("batches"),
                                   "anthropic_failures": anthropic_evidence.get("failures"),
                                   "anthropic_cache": anthropic_evidence.get("cache")}
                                  if "batches" in anthropic_evidence else {}))
    if "legacy_in_period_remaining" in anthropic_evidence:
        audit["anthropic"]["legacy_in_period_remaining"] = anthropic_evidence["legacy_in_period_remaining"]
    td = true_down(since=since, billed_rows=_billed_rows)       # estimates → billed actuals FIRST, so every
    if td.get("unpriced_incomplete"):
        return _mask_incomplete_reconciliation_totals(dict(since=since, period={"since": since, "until": None},
                    standing_gap={"status": "not evaluated"}, true_down=td, coverage_audit=audit,
                    errors={**errors, "unpriced_estimates": td["unpriced_incomplete"]},
                    complete=False, gap_rebuild_refused="unpriced estimate rows; existing gap rows preserved"))
    partial_provider_truth = bool(td.get("read_gaps")) or any(rows is None for rows in _billed_rows.values())
    if partial_provider_truth and ownership["unowned"]:
        return _mask_incomplete_reconciliation_totals(dict(since=since, period={"since": since, "until": None},
                    standing_gap={"status": "not evaluated"}, true_down=td, coverage_audit=audit, errors={**errors, "ledger_read": td["read_gaps"]},
                    ownership_migration=ownership, complete=False,
                    gap_rebuild_refused="unowned reconciliation gap rows; existing gap rows preserved"))
    readable_providers = tuple(provider for provider, rows in _billed_rows.items()
                               if rows is not None and provider not in td.get("read_gaps", {}))
    if td.get("read_gaps"):
        errors["ledger_read"] = td["read_gaps"]
    # Fallback project for batches with NO conversation evidence: a single-project repo's LLM provider account is
    # entirely THAT project (e.g. Acme's OpenAI/Anthropic spend is all 'nlp-pipeline'), so a no-evidence batch is the
    # repo's project, not truly 'unattributed' — that bucket is for genuinely MULTI-project repos only. This is the
    # "most-recent/primary task" rule the user asked for; it takes LLM attribution to ~100% for single-project orgs.
    try:
        from ...egress import saas_accessors
        _c = saas_accessors.resolve_saas_connection()
        _ps = _c.get("projects")
        fallback = "unattributed" if (isinstance(_ps, list) and len(_ps) > 1) else \
            (_c.get("project") or budget.resolve__project() or "unattributed").strip().lower()
    except Exception:
        fallback = "unattributed"
    # Attribute the gap BY PROJECT, AGENTICALLY: each batch → the SUBCONVERSATION that ran it → that segment's
    # LLM-classified project (with the repo/cwd as a PRIOR the LLM confirms/overrides). NEVER a regex keyword guess.
    # An evidenced batch (we know which repo ran it) always gets a real project; only a batch with NO conversation
    # at all falls to `fallback`. Populate the agentic cache with `spendguard accounting --run` (estimate-first).
    bmap = conv.batch_project_map()
    from .reconciliation_batch_projection import project_reconciliation_batch_totals
    prov_by_proj, excluded_billed_rows = project_reconciliation_batch_totals(
        readable_providers, _billed_rows, since, bmap, fallback)
    # match by PROJECT TOTAL, not (project, day): provider-billing day ≠ gate-record day, so a per-day match would
    # fail to subtract the gate-attributed spend and double-count it. But the gap must be DATED correctly (else
    # day/week/month/quarter periods are wrong) → SPREAD each project's NET gap across its actual provider-usage
    # days, proportional to provider $/day. Spreading the NET (not re-matching) avoids the per-day double-count.
    from .reconciliation_batch_projection import write_reconciliation_project_gaps
    provider_total, local_total, gap_usd, gap_rows, by_project = write_reconciliation_project_gaps(
        prov_by_proj, readable_providers, since, budget, partial_provider_truth,
        RECONCILE_GAP_MIN_PROJECT_USD, RECONCILE_GAP_REPORT_PRECISION,
        RECONCILE_GAP_MONEY_PRECISION, RECONCILE_GAP_MIN_DAY_USD)
    complete = audit.get("complete", False) and not errors
    result = dict(since=since, period={"since": since, "until": None}, provider_total=provider_total, gate_attributed=local_total,
                true_down=td, ownership_migration=ownership, excluded_billed_rows=excluded_billed_rows,
                ungoverned=round(gap_usd, 2), gap_rows=gap_rows, gap_by_project=by_project,
                coverage=round(local_total / provider_total * 100, 1) if provider_total else 100.0,
                errors=errors, providers_ok=[p for p in ("openai", "anthropic") if p not in errors],
                complete=complete,
                unaccounted=audit.get("openai", {}).get("unaccounted"),
                standing_gap=audit.get("standing_gap", {"status": "not evaluated"}),
                audit=audit)
    return _mask_incomplete_reconciliation_totals(result)




def _mask_incomplete_reconciliation_totals(result):
    if not result["complete"]:
        for container, fields in ((result, ("provider_total", "gate_attributed", "ungoverned", "gap_rows",
                                            "gap_by_project", "coverage")),
                                  (result.get("true_down", {}), ("trued_down", "by_model")),
                                  (result.setdefault("excluded_billed_rows", {}), ("out_of_window",))):
            for field in fields:
                container[field] = None
    return result


_RT_MARKER = "(realtime-history)"   # marker model for realtime backfilled from the gate's realtime_log
_RT_ORACLE_MARKER = "(realtime-oracle)"   # marker for realtime reconciled to the provider ADMIN-usage truth (timing-matched)
_RT_RECON_MARKER = "(realtime-reconstructed)"   # realtime reconstructed AGENTICALLY from conversations (admin-free, production)
_RT_RECON_UNATTRIBUTED_PROJECT = "unattributed"


def realtime_reconstruction_estimate(since=None):
    """READ-ONLY twin of record_realtime_reconstruction: spendguard's admin-free realtime $ ESTIMATE for a window,
    straight from the cache the periodic find writes (~/.spendguard/realtime_reconstruction.json — reconstructed from
    each session's recorded token records, priced by pricing.py, soft estimates already halved). This is the whole
    'know realtime WITHOUT an admin key' capability, read for display. Three DISTINCT outcomes (a corrupt cache is a
    DEPENDENCY FAILURE, never masked as absence): None = the find has NEVER run (no file); {"error": …} = the file
    exists but is unreadable/truncated; else {total, by_project, last_day, age_days, covers_window, dropped}. Every
    skipped input row is COUNTED in `dropped` (out_of_window / nonpositive), never dropped silently. covers_window=False
    means the find is STALE for this window (its newest row predates `since`) — a lower bound, shown as stale not
    current. Pure, $0; RECORDING it into the ledger is record_realtime_reconstruction's job."""
    import json
    import os
    import time
    since = since or config.month_start_utc()
    cache = str(config.HOME / "realtime_reconstruction.json")
    if not os.path.exists(cache):
        return None                                       # the find has never run — genuine absence, distinct from corrupt
    try:
        with open(cache) as _fh:                          # closed deterministically
            data = json.load(_fh)
    except (OSError, ValueError) as e:                    # unreadable / truncated / malformed JSON is a FAILURE, not absence
        return {"error": f"{type(e).__name__}: {str(e)[:120]}"}
    by_proj, total, last_day = {}, 0.0, ""
    out_of_window = nonpositive = 0                        # every discarded row is counted, never lost silently (I1)
    for r in data.get("rows", []):
        rday = str(r.get("day") or data.get("since") or since)[:10]
        if rday > last_day:
            last_day = rday                               # newest reconstructed day across ALL rows (drives staleness)
        if rday < since:
            out_of_window += 1
            continue                                      # outside the reconcile window (still counted toward last_day)
        usd = float(r.get("usd") or 0)
        if usd <= 0:
            nonpositive += 1                              # a non-positive reconstruction row is anomalous — surfaced, not lost
            continue
        proj = (r.get("project") or "").strip() or _RT_RECON_UNATTRIBUTED_PROJECT
        by_proj[proj] = by_proj.get(proj, 0.0) + usd
        total += usd
    # This measures age from a file modification time.
    age_days = round(max(0.0, (time.time() - os.path.getmtime(cache)) / 86400.0), 1)
    return {"total": round(total, 2),
            "by_project": [{"project": p, "cost": round(v, 2)} for p, v in sorted(by_proj.items())],
            "last_day": last_day, "age_days": age_days,
            "covers_window": bool(last_day) and last_day >= since,
            "dropped": {"out_of_window": out_of_window, "nonpositive": nonpositive}}


def record_realtime_reconstruction(since=None):
    """WIRE the agentic realtime reconstruction into the ledger (ADMIN-FREE, production realtime axis). The expensive
    FIND runs PERIODICALLY (scripts/reconstruct/realtime_find_batch.py: find→consolidate→clean) and writes a tightened
    cache (~/.spendguard/realtime_reconstruction.json: embeddings/batch/spendguard-meta excluded, printed-$ ground truth,
    soft estimates halved). THIS read-and-record is cheap and idempotent — marker rows (kind=realtime, _RT_RECON_MARKER)
    that are reversible + excluded from gate/cap, so re-running rebuilds them. Admin NEVER writes here (dev cross-check
    only). Each row records at its OWN day (the reconstruction now carries per-run `day` from conv.resolve), so a
    multi-month window folds into the right months instead of one lump day; caches without `day` fall back to the
    window start. Project identity comes from each evidence row; missing identity stays explicitly unattributed."""
    import spendguard.manage.admission.admission_accessors as budget
    import os, json
    cache = str(config.HOME / "realtime_reconstruction.json")   # config.HOME (respects SPENDGUARD_HOME), not a ~ literal
    if not os.path.exists(cache):
        return dict(recorded=0.0, rows=0, note="no reconstruction cache (run the periodic find/clean first)")
    try:
        with open(cache) as _fh:                      # closed deterministically
            data = json.load(_fh)
    except Exception:
        return dict(recorded=0.0, rows=0, note="cache unreadable")
    fallback_day = since or data.get("since") or config.month_start_utc()
    budget.resolve_clear_reconciled(model=_RT_RECON_MARKER)              # idempotent rebuild
    agg = {}
    for r in data.get("rows", []):
        proj = (r.get("project") or "").strip() or _RT_RECON_UNATTRIBUTED_PROJECT
        rday = str(r.get("day") or fallback_day)[:10]           # PER-RUN date → each row lands in ITS month, so the
        k = (proj, r.get("provider") or "?", rday)              # current-month reconcile sees current-month realtime
        agg[k] = agg.get(k, 0.0) + float(r.get("usd") or 0)
    rec, n, skipped = 0.0, 0, 0
    for (proj, prov, rday), usd in agg.items():
        if usd <= 0:
            skipped += 1                                        # reconstruction rows are spend (usd>0); count any non-positive, never drop silently
            continue
        budget.resolve_record_reconciled(day=rday, provider=prov, cost=round(usd, 2), project=proj,
                                 kind="realtime", model=_RT_RECON_MARKER)
        rec += usd; n += 1
    return dict(recorded=round(rec, 2), rows=n, skipped=skipped, since=fallback_day)


def reconcile_realtime(since=None):
    """Reconcile REALTIME spend into the ledger — the source historically dropped (regular key = batch only; realtime
    is NOT chat-reconstructable). Two paths:

    ADMIN-ORACLE (dev; SPENDGUARD_ADMIN_ORACLE + admin keys): reconcile to the PROVIDER admin-usage TRUTH, timing-
    matched per project (`realtime_oracle.by_project_day`) and RECORDED into the ledger — mirroring the batch reconcile
    (truth − gate-live = gap, recorded per project). This is how the real ~$1.5k of historical realtime reaches the
    org. Recording it (not just printing) means the no-admin-key CLIENT then PUSHES it like any other spend, and the
    completeness verdict reads reconciled instead of UNDER. Record once, never re-derive.

    DEFAULT (no admin key): import the gate's own realtime_log as the $-floor (max(0, log − gate-recorded) per
    provider/day). The FORWARD fix for full coverage with no admin key is the gate's inline true-up (records actual
    tokens at call time). Idempotent (clears + rebuilds the marker rows each run)."""
    import spendguard.manage.admission.admission_accessors as budget
    from ...config import RT_LOG
    import os
    since = since or config.month_start_utc()

    # ADMIN KEYS ARE DEV-ASSIST ONLY — they can NEVER be part of the main path. The admin-oracle-into-ledger block that
    # used to live HERE (record provider admin-usage truth as realtime spend) is DELETED on purpose: it made admin a
    # production reconcile input, the exact thing we forbid. The realtime axis is reconstructed AGENTICALLY from the
    # conversations — `resources.reconstruct_remote_llm` reads each session's recorded token records, classifies every
    # run (if it isn't batch it's realtime), prices the in/out tokens via pricing.py, attributes via the same
    # session_classification as batch — and is recorded by the CORE reconcile as its own marker. Admin appears ONLY in a
    # separate DEV cross-check (`scripts/audit/…`) that INDICATES the reconstruction's gap; it never writes the ledger.

    # ── PRODUCTION realtime axis: fold in the agentic conversational reconstruction (admin-free, from the cache) ──
    record_realtime_reconstruction()

    # ── gate realtime_log floor (forward inline true-up; no admin, no network) ──
    # CRITICAL: do NOT touch _RT_ORACLE_MARKER here. Those rows are the historical realtime truth, RECORDED ONCE by a
    # dev oracle run; the daily scheduler runs this path (no admin key) and must PERSIST them, not wipe them. The
    # RT_LOG gap recorded below is ~0 once the oracle has run (log ≈ gate-live), so the two coexist without double.
    if not os.path.exists(RT_LOG):
        return dict(since=since, imported=0.0, rows=0)
    budget.resolve_clear_reconciled(since=since, model=_RT_MARKER)        # rebuild ONLY our own log-floor markers (idempotent)
    try:
        _fh = open(RT_LOG)
    except OSError:
        return dict(since=since, imported=0.0, rows=0)
    from .realtime_log_floor import collect_realtime_log_floor
    log_pd, skipped, excluded_log_rows = collect_realtime_log_floor(_fh, since)
    if skipped:
        # Surface the loss (same rule the realtime_oracle skips follow): a silently-dropped line undercounts the
        # realtime floor with nothing signalling it. A trace makes the (lower-bound) gap visible.
        from ...config import warn_once
        warn_once(f"[ledger_sync] {skipped} unparseable RT_LOG line(s) SKIPPED in reconcile_realtime — the realtime "
                  f"floor is a lower bound by their unknown cost.")
    gate_pd = budget.resolve_by_provider_day(kind="realtime", since=since)   # REAL gate realtime (markers just cleared)
    try:
        from ...egress import saas_accessors
        _c = saas_accessors.resolve_saas_connection()
        _ps = _c.get("projects")
        fallback = "unattributed" if (isinstance(_ps, list) and len(_ps) > 1) else \
            (_c.get("project") or budget.resolve__project() or "unattributed").strip().lower()
    except Exception:
        fallback = "unattributed"
    imported, rows = 0.0, 0
    for (prov, day), log_cost in log_pd.items():
        gap = log_cost - gate_pd.get((prov, day), 0.0)           # log has more than the ledger saw → the stranded gap
        if gap > 0.005:
            budget.resolve_record_reconciled(day, prov, gap, project=fallback, kind="realtime", model=_RT_MARKER)
            imported += gap
            rows += 1
    return dict(since=since, imported=round(imported, 4), rows=rows, excluded_log_rows=excluded_log_rows)


def _leak_cache_path():
    from ... import config
    return config.HOME / "leak_line.json"


def cached_leak_line():
    """(line_or_None, age_seconds) from the LAST computed leak line, or None if never computed.
    Data efficiency: the provider pull behind leak_line() takes minutes; it already runs in the daily
    report / close, and each successful run persists its verdict here as a byproduct. Fast readers
    (`spendguard doctor`) reuse that knowledge with its age instead of re-pulling 30 days of billing."""
    import json
    import time
    try:
        d = json.loads(_leak_cache_path().read_text())
        # This measures the age of a stamp persisted by another process.
        return d.get("line"), max(0.0, time.time() - float(d["ts"]))
    except Exception:
        return None


def realtime_check(recorded, since=None):
    """Realtime, both directions, WITHOUT an admin key.

    The comparator is the gate's OWN realtime log — every call the gate saw, written at call time. It is a
    FLOOR, not a bill: it cannot see spend from an ungated interpreter (that is `spendguard coverage`'s job).
    But it can prove the one thing nothing else was checking — that the LEDGER does not claim MORE than the
    gate ever observed. A ledger above its own log has invented money, which is the failure mode the batch
    lane already alarms on and realtime did not.

    Admin keys stay out of this ON PURPOSE: they are a DEV cross-check only, and real use must never need one.

    `since` MUST match the window `recorded` was summed over. The first run of this check compared one month of
    ledger against an all-time log and reported $226 missing that was never missing — an alarm that cries wolf
    is worse than no alarm, because the next real one gets ignored."""
    import os, json
    from ...config import RT_LOG                 # the gate's own call log — written locally, no key, no network
    log_total = 0.0
    seen = False
    skipped = 0
    excluded_log_rows = {"out_of_window": 0, "missing_day": 0}
    try:
        if os.path.exists(RT_LOG):
            seen = True
            with open(RT_LOG) as _fh:                # `with` → deterministic close (the handle was leaked)
                for ln in _fh:
                    try:
                        r = json.loads(ln)
                        if since and (r.get("day") or "") < since:     # same window as `recorded`, or it lies
                            excluded_log_rows["missing_day" if not r.get("day") else "out_of_window"] += 1
                            continue
                        log_total += float(r.get("cost") or 0)
                    except Exception:
                        skipped += 1                 # a malformed line is dropped log-floor — count it, never drop it silently
                        continue
    except Exception:
        seen = False
    if skipped:
        # Same rule as reconcile_realtime: a silently-dropped line makes log_total a LOWER BOUND, so the
        # recorded-vs-log comparison could under-read the gap and falsely look reconciled. Surface it.
        from ...config import warn_once
        warn_once(f"[ledger_sync] {skipped} unparseable RT_LOG line(s) SKIPPED in realtime_check — log_total is a "
                  f"lower bound; the recorded-vs-log comparison may under-read the gap.")
    if not seen:
        return {"recorded": recorded, "log": None, "over": 0.0, "under": 0.0,
                "excluded_log_rows": excluded_log_rows}
    return {"recorded": recorded, "log": log_total, "excluded_log_rows": excluded_log_rows,
            "over": max(0.0, round(recorded - log_total, 2)),      # ledger claims MORE than the gate ever saw
            "under": max(0.0, round(log_total - recorded, 2))}     # the gate saw calls the ledger never got


def _print_realtime_check(recorded, since=None):
    c = realtime_check(recorded, since=since)
    if c["log"] is None:
        print(f"  real-time: ${recorded:.2f} recorded — no gate log to cross-check against yet "
              f"(the log is written as calls happen; no admin key is ever required).")
        return
    material = max(1.0, 0.05 * max(c["log"], recorded))
    print(f"  real-time: ${recorded:.2f} recorded vs ${c['log']:.2f} the gate actually logged "
          f"(local cross-check, no admin key)")
    if c["over"] > material:
        print(f"    ⚠ the ledger claims ${c['over']:.2f} MORE than the gate ever observed — that money was "
              f"not seen being spent. Find it with `spendguard quarantine --list`.")
    elif c["under"] > material:
        print(f"    ⚠ ${c['under']:.2f} of logged calls never reached the ledger — recording is dropping "
              f"calls (look for 'accounting FAILED' warnings), not a provider gap.")


def _render_leak_line(c):
    if c["post_p"] <= 0 and c.get("pre_ledger", 0) <= 0.5:
        return None
    post_p, leak, cap, pre = c["post_p"], c["leak"], c.get("capture_rate", 100.0), c.get("pre_ledger", 0.0)
    # A material NET shortfall means provider truth hasn't been reconciled into the ledger yet (stale/never-run
    # reconcile) — `spendguard saas reconcile` (free) closes it. It is NOT "ungoverned spend / install the gate":
    # reconcile always absorbs the $ gap; ungated SOURCES are `spendguard coverage`'s job, not this metric's.
    if leak > max(2.0, 0.03 * post_p):
        return (f"ledger batch: ${leak:.2f} behind provider since {c['cutoff']} ({c['coverage']:.0f}% dollar coverage of priced batches) "
                f"— run `spendguard saas reconcile` (free) to refresh.")
    # The mirror direction gets the SAME materiality and the SAME prominence. A one-liner that can only ever
    # say "✓ accounted" will report a clean bill on a ledger claiming double what the provider billed.
    over = c.get("overhang", 0.0)
    if over > max(2.0, 0.03 * post_p):
        return (f"ledger batch: ${over:.2f} ABOVE provider since {c['cutoff']} ({c['coverage']:.0f}% dollar coverage of priced batches) "
                f"— ceiling estimates not yet trued down; `spendguard saas reconcile` (free), then "
                f"`spendguard quarantine` for whatever survives.")
    cap_s = f"gate captured {cap:.0f}% live" + ("" if cap >= 80 else " — `spendguard coverage` lists any ungated sources")
    pre_s = f"; ${pre:.0f} pre-batch-recording (one reconcile absorbs it)" if pre > 0.5 else ""
    return f"ledger batch: ✓ {c['coverage']:.0f}% dollar coverage of priced batches since {c['cutoff']}, no material leak — {cap_s}{pre_s}."


def leak_line(since=None, strict_provider_fetch=False, read_budget=None):
    """One-line batch status for the report (or None if nothing to compare). Distinguishes:
      • a real LEAK — provider truth NOT in the ledger at all (alarm, ungoverned spend);
      • a capture-rate gap — gate didn't record it live, but reconcile backfilled it (accounted, just not captured
        at the source — informational, NOT an alarm);
      • pre-batch-recording history — provider batch before the gate tracked batch (expected; one reconcile absorbs it).
    Reporting a capture-rate gap as a LEAK is the bug this fixes: it cried '~$1.9k ungoverned, install the gate' when
    every batch since recording began was in fact accounted.
    Every SUCCESSFUL computation (including a 'nothing to compare' None — that too is knowledge) persists to
    leak_line.json for cached_leak_line() readers; a failed compute is NOT cached (failure isn't knowledge)."""
    try:
        c = _compute(since, read_budget=read_budget) if read_budget is not None else _compute(since)
    except Exception as e:
        if strict_provider_fetch:
            raise
        return f"ledger batch: could not determine reconciliation status ({type(e).__name__}: {e})"
    line = _render_leak_line(c)
    from ...ledger_writer import ledger_bulk_scope_matches
    if ledger_bulk_scope_matches(config.db_path()):
        # Coverage can include pending reserved-connection rows; never persist
        # that observation beyond the transaction which owns it.
        return line
    try:
        import time
        # This cache stamp is persisted.
        config.update_json(_leak_cache_path(), lambda _d: {"line": line, "ts": time.time()})
    except Exception:
        if strict_provider_fetch:
            raise
    return line


def sync(since=None):
    import spendguard.manage.admission.admission_accessors as budget
    since = since or config.month_start_utc()
    batches = None
    anthropic_evidence = {}
    try:
        from .reconcile_openai import fetch_batches, load_key
        batches = list(fetch_batches(load_key()))
        from .anthropic_coverage_evidence import capture_anthropic_evidence_from
        (prov, pending), anthropic_evidence = capture_anthropic_evidence_from(
            lambda: _provider_batch_by_day(since, batches=batches), anthropic_evidence)
    except Exception as e:
        failed_provider = getattr(e, "provider", "openai")
        audit_completeness(since=since, batches=batches,
                           batch_fetch_error=e if batches is None else None,
                           provider_errors={failed_provider: str(e)},
                           **({"anthropic_batches": anthropic_evidence.get("batches"),
                               "anthropic_failures": anthropic_evidence.get("failures"),
                               "anthropic_cache": anthropic_evidence.get("cache")}
                              if "batches" in anthropic_evidence else {}))
        error = f"could not determine provider totals or reconciliation status ({type(e).__name__}: {e})"
        print(error)
        return {"error": error}
    audit = audit_completeness(since=since, batches=batches,
                               **({"anthropic_batches": anthropic_evidence.get("batches"),
                                   "anthropic_failures": anthropic_evidence.get("failures"),
                                   "anthropic_cache": anthropic_evidence.get("cache")}
                                  if "batches" in anthropic_evidence else {}))
    from .batch_verdict_storage import print_current_batch_audit
    print_current_batch_audit(audit, since)
    accounted = budget.resolve_by_day(kind="batch", since=since, exclude_reconciled=False)    # gate-recorded + reconciled backfill = ACCOUNTED
    gate_only = budget.resolve_by_day(kind="batch", since=since, exclude_reconciled=True)     # what the gate captured LIVE (capture-rate)
    local_rt = budget.resolve_by_day(kind="realtime", since=since)
    meta = budget.resolve_by_day(kind="meta", since=since)
    cutoff = budget.resolve_ledger_start("batch") or budget.resolve_ledger_start() or since          # the batch axis started recording here

    print(f"reconcile-ledger — provider billing vs the local ledger (batch), since {since}")
    print("  ledger = gate-recorded LIVE + reconciled-from-provider backfill.  leak = NET provider minus ledger.")
    if cutoff and cutoff > since:
        print(f"  ⚠ batch recording began {cutoff}; provider batch before that is pre-ledger (expected, not a leak).")
    print(f"\n  {'day':<12}{'provider':>11}{'ledger':>11}{'gate live':>11}{'Δ vs prov':>11}  status")
    days = sorted(set(prov) | set(accounted))
    p_tot = a_tot = g_tot = post_p = post_a = post_g = 0.0
    for d in days:
        p, a, g = prov.get(d, 0.0), accounted.get(d, 0.0), gate_only.get(d, 0.0)
        p_tot += p; a_tot += a; g_tot += g
        gap = p - a                                          # signed: provider − accounted on THIS day (day-spread noise)
        if d < cutoff:
            status = "· pre-ledger (expected)"
        else:
            post_p += p; post_a += a; post_g += g
            # A day that received SPREAD backfill is not comparable per-day at all: reconcile caps accounted ≤
            # provider at the TOTAL, then spreads the backfill across provider-usage days rather than the days
            # the gate recorded on. Labelling such a row "over-covered" states a finding where there is only an
            # artifact — so it is now named as not-comparable, and a status is computed ONLY where the day
            # stands on its own (no backfill). The NET, below, is the number that means something.
            spread = (a - g) > max(0.01, 0.01 * max(p, a))     # this day carries reconciled backfill
            if spread:
                status = "— (backfill spread across days; compare the NET, not this row)"
            elif gap > max(0.5, 0.05 * p):
                status = "under-covered"
            elif gap < -max(0.5, 0.05 * max(p, a)):
                status = "over-covered"
            else:
                status = "ok"
        print(f"  {d:<12}{('$%.2f' % p):>11}{('$%.2f' % a):>11}{('$%.2f' % g):>11}{('$%+.2f' % gap):>11}  {status}")
    print(f"  {'TOTAL':<12}{('$%.2f' % p_tot):>11}{('$%.2f' % a_tot):>11}{('$%.2f' % g_tot):>11}")
    cov = (post_a / post_p * 100) if post_p else 100.0
    cap = (post_g / post_p * 100) if post_p else 100.0
    leak = max(0.0, round(post_p - post_a, 2))                # the ONE honest leak number: net provider − accounted
    print(f"\n  since batch recording began ({cutoff}): provider ${post_p:.2f} vs ledger ${post_a:.2f} → {cov:.0f}% dollar coverage of priced batches")
    print(f"  of that, the gate captured ${post_g:.2f} LIVE ({cap:.0f}%); the rest was reconciled from provider truth.")
    overhang = max(0.0, round(post_a - post_p, 2))
    material = max(2.0, 0.03 * post_p)                        # same materiality both directions
    if leak > material:
        print(f"  ⚠ ${leak:.2f} net provider batch since {cutoff} isn't reconciled yet — run `spendguard saas reconcile` "
              f"(free) to refresh. (Not 'ungoverned': reconcile closes the $ gap; `spendguard coverage` finds ungated sources.)")
    elif post_p > 0:
        print(f"  ✓ no material leak — ${leak:.2f} net unreconciled (staleness only).")
    else:
        print("  (no provider batch billing since recording began yet — re-run after the next gated batch.)")
    # The mirror. A ledger that only ever alarms on MISSING money will happily report a clean bill while
    # claiming 2× what the provider charged — which is exactly how an impossible estimate went unnoticed.
    if overhang > material:
        print(f"  ⚠ OVER-COVERED by ${overhang:.2f} ({cov:.0f}% of provider truth) — the ledger claims MORE than "
              f"{('the provider billed')}. Batch estimates are max_tokens CEILINGS, so some overhang is expected "
              f"until they are trued down: run `spendguard saas reconcile` (free), then re-check. Whatever "
              f"survives that was never real spend — find it with `spendguard quarantine`.")
    elif post_p > 0 and overhang > 0:
        print(f"  ✓ no material over-count — ${overhang:.2f} above provider truth (unreconciled ceiling estimates).")
    _print_realtime_check(sum(local_rt.values()), since=since)
    print(f"  spendguard meta (advisor): ${sum(meta.values()):.2f}")
    # work done this month — context for the spend above (git commits + LLM intents per project). Same data the
    # sync pushes to the org; shown here so a reconcile reports BOTH "what it cost" and "what got done".
    try:
        from . import workdone
        wd = sorted(workdone.rollup_workdone(since=since, by="month"), key=lambda x: -x.get("n_commits", 0))
        if wd:
            print("\n  work done (context for the spend):")
            for r in wd[:6]:
                top = sorted((r.get("intents") or {}).items(), key=lambda x: -x[1])[:2]
                ints = (" · LLM: " + ", ".join(f"{i}×{n}" for i, n in top)) if top else ""
                print(f"    [{r['project'] or '?'}] {r['n_commits']} commits, {r['active_days']} active day(s){ints}")
    except Exception:
        pass
    if pending:
        print(f"  ({pending:,} OpenAI requests in flight — not yet billed)")
    return dict(provider=p_tot, local=a_tot, gate=g_tot, coverage=cov, capture_rate=cap, leak=leak)


def _provider_total(since):
    """Provider-billed LLM total (the TRUTH) since `since` — OpenAI + Anthropic, as billed. Returns None (UNKNOWN) if
    EITHER provider fetch fails OR an UNPRICED model made the sum incomplete — never a silent partial/zero that would
    masquerade as 'fully reconciled'. (An unpriced model prices to $0 in openai_by_day, so its real $ is missing from the
    sum; a $0-understated total presented as truth would generate a wrong reconcile residual.) A DELIBERATE spend refusal
    / deadline from a fetch PROPAGATES — it is never downgraded to a plain 'fetch failed'."""
    from ... import pricing
    import spendguard.manage.admission.admission_accessors as _g
    total, err = 0.0, False
    try:
        from ..spend_reporting import spend_reporting_accessors
        _unpriced_before = sum(pricing.UNPRICED_SEEN.values())
        oai, _ = spend_reporting_accessors.resolve_openai_by_day()
        if sum(pricing.UNPRICED_SEEN.values()) > _unpriced_before:
            err = True                                     # openai_by_day priced a model at $0 (unknown) → total INCOMPLETE
        total += sum(v for d, v in oai.items() if d >= since)
    except Exception as e:
        if _g.resolve_is_deliberate_stop(e):
            raise                                          # a spend refusal / deadline HALTS the reconcile, never err=True
        err = True
    try:
        from . import reconcile_anthropic as anth
        _unpriced_before = sum(pricing.UNPRICED_SEEN.values())
        an, _ = anth.cost_by_day(since=since)
        if sum(pricing.UNPRICED_SEEN.values()) > _unpriced_before:
            err = True
        total += sum(v for d, v in an.items() if d >= since)
    except Exception as e:
        if _g.resolve_is_deliberate_stop(e):
            raise
        err = True
    return None if err else round(total, 2)


def _gate_captured_rows(since):
    """Gate-recorded (attributed) batch LLM spend by project — the CAPTURED side, as reconcile.Source rows."""
    import spendguard.manage.admission.admission_accessors as budget
    by = {}
    for (proj, _day), gv in budget.resolve_gate_by_project_day(kind="batch", since=since).items():
        by[proj] = by.get(proj, 0.0) + gv
    return [{"cost": round(v, 2), "project": p} for p, v in by.items()]


class LLMSource:
    """reconcile.Source adapter for LLM provider spend. truth = provider billing (OpenAI + Anthropic); captured =
    gate-recorded batch by project; the gap is attributed by conversation/intent evidence INSIDE
    reconcile_into_ledger (batch→conv→project), so attribute_gap returns [] here and the residual is surfaced."""
    name = "llm"

    def __init__(self, conn=None, since=None):
        from ...egress import saas_accessors
        try:
            self._conn = conn if conn is not None else saas_accessors.resolve_saas_connection()
        except Exception:
            self._conn = {}
        self._since = since or config.month_start_utc()

    def conn(self):
        return self._conn

    def truth_total(self, since=None):
        return _provider_total(since or self._since)

    def captured(self, since=None):
        return _gate_captured_rows(since or self._since)

    def attribute_gap(self, gap, since=None):
        # the gap that reconcile_into_ledger already attributed by conversation/intent evidence (batch→conv→project),
        # stored as reconciled rows. If reconcile hasn't run, this is empty → the residual warns to run it.
        import spendguard.manage.admission.admission_accessors as budget
        return [{"cost": round(v, 2), "project": p}
                for p, v in budget.resolve_reconciled_by_project(since or self._since).items()]


class RealtimeSource:
    """reconcile.Source adapter for REALTIME LLM. captured = gate-recorded realtime by project — the INLINE true-up:
    actual response tokens recorded AT CALL TIME (exact, no admin key, no reconstruction). truth = the providers'
    admin USAGE report (dev cross-check) when an admin key is present, else None — without it there is no provider
    realtime check and correctness rests on gate COVERAGE (`spendguard coverage`). attribute_gap=[]: realtime is NOT
    chat-reconstructable (proven — the tokens aren't in the transcripts), so a large residual is a COVERAGE gap to
    surface (ungated calls), never to fill with a guess. This makes the daily cross-check cover batch + realtime + GPU."""
    name = "realtime"

    def __init__(self, conn=None, since=None):
        from ...egress import saas_accessors
        try:
            self._conn = conn if conn is not None else saas_accessors.resolve_saas_connection()
        except Exception:
            self._conn = {}
        self._since = since or config.month_start_utc()

    def conn(self):
        return self._conn

    def truth_total(self, since=None):
        """Realtime has NO independently-verified bill without an admin key (dev-only, opt-in via SPENDGUARD_ADMIN_ORACLE)
        — so `truth` stays None. But None is NOT 'unknown': spendguard's admin-free RECONSTRUCTION is its estimate of
        realtime, surfaced via self.estimate (+ a freshness note) so the cross-source view reads ESTIMATED, not a failed
        fetch (the misleading 'bill could not be read (key/network)'). Recording it into the ledger is reconcile_realtime's
        job; this only READS it for display. Admin stays a DEV cross-check that never gates the shipped-client path."""
        import os
        since = since or self._since
        self.estimate = None
        self.note = None
        if os.environ.get("SPENDGUARD_ADMIN_ORACLE"):         # DEV cross-check only — never the shipped-client path
            from ..spend_reporting import spend_reporting_accessors
            return spend_reporting_accessors.resolve_admin_billed_realtime_total(
                since)                                               # None unless an admin key is also set
        est = realtime_reconstruction_estimate(since)
        if est is None:
            self.note = "no realtime reconstruction yet — run scripts/reconstruct/realtime_find_batch.py (admin-free)"
        elif est.get("error"):
            self.note = f"realtime reconstruction cache UNREADABLE ({est['error']}) — re-run the find"
        elif not est["covers_window"]:
            self.estimate = est
            self.note = (f"realtime reconstruction STALE for this window (newest {est['last_day'] or 'n/a'}, cache "
                         f"{est['age_days']}d old) — run scripts/reconstruct/realtime_find_batch.py to refresh")
        else:
            self.estimate = est
            self.note = f"realtime is a RECONSTRUCTED estimate (admin-free), cache {est['age_days']}d old"
        return None

    def captured(self, since=None):
        import spendguard.manage.admission.admission_accessors as budget
        by = {}
        for (proj, _day), v in budget.resolve_gate_by_project_day(kind="realtime", since=since or self._since).items():
            by[proj] = by.get(proj, 0.0) + v
        return [{"cost": round(v, 2), "project": p} for p, v in by.items()]

    def attribute_gap(self, gap, since=None):
        return []                                             # not chat-reconstructable; residual = coverage gap, surfaced


def main(argv=None):
    ap = argparse.ArgumentParser(prog="spendguard reconcile-ledger")
    add_registered_cli_argument(ap, 'reconcile-ledger/ledger_sync.main/ap/--since')
    a = ap.parse_args(argv)
    sync(since=a.since)
    return 0


from . import reconciliation_accessors
reconciliation_accessors.set_LLMSource_resolver(LLMSource)
reconciliation_accessors.set_RealtimeSource_resolver(RealtimeSource)


def run_periodic_leak_cache_refresh():
    """Record a bounded failure or refresh the cache from complete provider data."""
    import logging
    from logging.handlers import RotatingFileHandler
    try:
        leak_line(strict_provider_fetch=True, read_budget=config.LEAK_CACHE_REFRESH_READ_TIME_BUDGET_S)
    except Exception as error:
        config.HOME.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(config.HOME / LEAK_REFRESH_FAILURE_LOG_BASENAME,
                                      maxBytes=LEAK_REFRESH_FAILURE_LOG_MAX_BYTES,
                                      backupCount=LEAK_REFRESH_FAILURE_LOG_BACKUPS)
        try:
            handler.emit(logging.LogRecord(__name__, logging.ERROR, __file__, 0,
                                           f"leak cache refresh FAILED: {type(error).__name__}: {error}", (), None))
        finally:
            handler.close()
        raise
