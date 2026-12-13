"""Quantify spend GUARDED (cache hits, blocked calls, cascade, advisor, plan-vs-API) as a DISTRIBUTION.

Each saving is an independent-ish random variable: a point estimate (`amount`) with a confidence-derived spread
(CV). We model each as LOGNORMAL (positive, right-skewed) and emit its cumulants; cumulants ADD over the
independent sum, so per (day, project, source) cumulant SUMS roll up to ANY scope on the server, which recovers
mean / median / std / skewness / excess-kurtosis + p10..p90. Saving events are recorded into the same SQLite
ledger as charges (a separate `savings` table). Sources beyond cache/block/cascade (advisor, plan-vs-API) call
record_saving() too — same pipe.
"""
from spendguard.generate.execution import execution_accessors as _execution_accessors
import datetime
import math
from functools import partial
from pathlib import Path

from ... import config
import spendguard.manage.admission.admission_accessors as budget
from decimal import Decimal, localcontext
import logging
from spendguard.store.money_ledger.ledger_write_decorators import best_effort_ledger_function
from spendguard.store.spend_search.ledger_read_accessors import resolve_stream_decision_aggregate_dicts, resolve_normalize_ledger_time_bound as normalize_ledger_time_bound, resolve_bind_ledger_time_bound as bind_ledger_time_bound
from ...money_scale import NANO_USD_PER_USD, real_usd_to_nano_usd, nano_usd_to_usd, assert_nano_total_matches

SAVINGS_NANO_COLUMNS = {column: f"{column}_nano" for column in ("amount",)}


def _savings_nano_amounts(amount):
    # Fixed-signature writers accept only raw amounts; nano mirrors are derived.
    return (None if amount is None else real_usd_to_nano_usd(float(amount)),)


def _backfill_savings_nano_columns(connection, missing_columns):
    conversion_gaps = []
    for raw_column, nano_column in SAVINGS_NANO_COLUMNS.items():
        if nano_column not in missing_columns:
            continue
        for storage_row_id, raw_amount in connection.execute(f"SELECT rowid,{raw_column} FROM savings"):
            try:
                nano_amount = None if raw_amount is None else real_usd_to_nano_usd(raw_amount)
            except (ValueError, TypeError, OverflowError) as conversion_error:
                conversion_gaps.append((storage_row_id, raw_column, str(conversion_error)))
                continue
            connection.execute(f"UPDATE savings SET {nano_column}=? WHERE rowid=?", (nano_amount, storage_row_id))
    if conversion_gaps:
        raise ValueError(f"savings_nano_invalid_amount_gap count={len({gap[0] for gap in conversion_gaps})} "
                         f"amount_count={len(conversion_gaps)} rows={conversion_gaps!r}")
    for raw_column, nano_column in SAVINGS_NANO_COLUMNS.items():
        nano_total = sum(row[0] for row in connection.execute(
            f"SELECT {nano_column} FROM savings WHERE {nano_column} IS NOT NULL"))
        converted_total = sum(real_usd_to_nano_usd(row[0]) for row in connection.execute(
            f"SELECT {raw_column} FROM savings WHERE {raw_column} IS NOT NULL"))
        # Python integer accumulation and Decimal scaling stay exact independently
        # of ambient Decimal precision and SQLite SUM integer overflow.
        assert_nano_total_matches(nano_total, nano_usd_to_usd(converted_total),
                                  tolerance_usd='0', label=f"savings.{raw_column}")
        float_total = connection.execute(f"SELECT SUM({raw_column}) FROM savings").fetchone()[0]
        # Nano is now more precise than the historical float sum; informational only.
        exact_usd = nano_usd_to_usd(nano_total)
        historical_usd = Decimal(str(float_total or 0))
        with localcontext() as delta_context:
            carry_digits = 2
            delta_context.prec = (max(exact_usd.adjusted(), historical_usd.adjusted())
                                  - min(exact_usd.as_tuple().exponent, historical_usd.as_tuple().exponent)
                                  + carry_digits)
            delta = exact_usd - historical_usd
        logging.getLogger(__name__).info("savings_nano_float_sum_delta column=%s delta_usd=%s", raw_column, delta)


def _initialize_savings_nano_schema(connection):
    existing_columns = {row[1] for row in connection.execute("PRAGMA table_info(savings)")}
    missing_columns = set(SAVINGS_NANO_COLUMNS.values()) - existing_columns
    for nano_column in SAVINGS_NANO_COLUMNS.values():
        if nano_column in missing_columns:
            connection.execute(f"ALTER TABLE savings ADD COLUMN {nano_column} INTEGER")
    if missing_columns:
        _backfill_savings_nano_columns(connection, missing_columns)


# per-source confidence → coefficient of variation (lower confidence ⇒ wider spread). certain ⟂ counterfactual.
# best-value = the auto-selector chose a cheaper (model, effort) that held the intent's MEASURED quality bar; it is a
# counterfactual (the baseline call was never made), a little more grounded than a blind advisor swap since the pick
# is backed by recorded good_rate — hence a touch above 'advisor', still well below the CERTAIN (measured) sources.
CONFIDENCE = {"cache": 0.95, "block": 0.70, "cascade": 0.90, "advisor": 0.50, "compaction": 0.65,
              "realized": 0.90, "best-value": 0.55, "delegate": 0.55}   # delegate uses measured overage rate
CERTAIN = ("cache", "block", "cascade", "realized", "prompt_cache")   # vs counterfactual: advisor, compaction, best-value

# EST-VALUE is the plan-served saving (work run $0 on a subscription plan instead of the metered API). It is ALREADY
# its own axis (est_chat_usd / lane_value / the receipt's est-value line), so it must NEVER also be booked here as a
# saving — that double-counts the same avoided dollars. `plan` is RESERVED for exactly that reason: record_saving
# refuses it, loudly, rather than silently inflating the tally. (The dominant "advisor/routing" saving IS this axis.)
_RESERVED_SOURCES = ("plan",)
SAVED_SINCE_SOURCE_SQL = "SELECT source,COALESCE(SUM(amount),0) AS amount FROM savings {where} GROUP BY source"
DECISIONS_SUMMARY_TOTAL_SQL = f"SELECT COUNT(*) AS decisions,CASE WHEN COUNT(saved_usd_nano)=COUNT(*) THEN ROUND(COALESCE(SUM(saved_usd_nano),0)/{NANO_USD_PER_USD}.0,4) ELSE NULL END AS saved_usd FROM decisions {{where}}"
DECISIONS_SUMMARY_INTENT_SQL = f"""SELECT COALESCE(intent,'(none)') AS intent,COUNT(*) AS decisions,
CASE WHEN COUNT(saved_usd_nano)=COUNT(*) THEN ROUND(COALESCE(SUM(saved_usd_nano),0)/{NANO_USD_PER_USD}.0,4) ELSE NULL END AS saved_usd FROM decisions {{where}}
GROUP BY COALESCE(intent,'(none)') ORDER BY saved_usd DESC LIMIT ?"""
DECISIONS_SINCE_ROWID_CTE_SQL = (
    "WITH matching_decision_rowids AS MATERIALIZED "
    "(SELECT rowid FROM decisions WHERE day BETWEEN ? AND ?) "
)
DECISIONS_SUMMARY_TOTAL_SINCE_SQL = (
    DECISIONS_SINCE_ROWID_CTE_SQL
    + "SELECT COUNT(*) AS decisions,"
    f"CASE WHEN COUNT(saved_usd_nano)=COUNT(*) THEN ROUND(COALESCE(SUM(saved_usd_nano),0)/{NANO_USD_PER_USD}.0,4) ELSE NULL END AS saved_usd "
    "FROM decisions WHERE rowid IN (SELECT rowid FROM matching_decision_rowids)"
)
DECISIONS_SUMMARY_INTENT_SINCE_SQL = (
    DECISIONS_SINCE_ROWID_CTE_SQL
    + "SELECT COALESCE(intent,'(none)') AS intent,COUNT(*) AS decisions,"
    f"CASE WHEN COUNT(saved_usd_nano)=COUNT(*) THEN ROUND(COALESCE(SUM(saved_usd_nano),0)/{NANO_USD_PER_USD}.0,4) ELSE NULL END AS saved_usd "
    "FROM decisions WHERE rowid IN (SELECT rowid FROM matching_decision_rowids) "
    "GROUP BY COALESCE(intent,'(none)') ORDER BY saved_usd DESC LIMIT ?"
)


def _savings_db():
    return config.pooled_ledger_conn('_savings_db', _ensure_guard_savings_schema)


def _ensure_guard_savings_schema(db):
    db.execute("SAVEPOINT savings_nano_schema")
    try:
        _initialize_guard_savings_schema(db)
        db.execute("RELEASE SAVEPOINT savings_nano_schema")
    except BaseException:
        db.execute("ROLLBACK TO SAVEPOINT savings_nano_schema")
        db.execute("RELEASE SAVEPOINT savings_nano_schema")
        raise
    db.commit()


def _initialize_guard_savings_schema(db):
    db.execute("CREATE TABLE IF NOT EXISTS savings "
               "(ts TEXT, day TEXT, project TEXT, source TEXT, amount REAL, cv REAL)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_savings_day ON savings(day)")
    _initialize_savings_nano_schema(db)


@best_effort_ledger_function
def record_saving(source, amount, confidence=None, project=None):
    """Record one guarded-spend event (amount = $ that did NOT get spent because spendguard intervened).
    Never raises — guarding must not break the call path."""
    try:
        amount = float(amount or 0)
        if amount <= 0:
            return
        if source in _RESERVED_SOURCES:           # plan-served $ is the EST-VALUE axis — booking it here double-counts
            from ... import config
            config.warn_once(f"[spendguard] record_saving({source!r}) REFUSED — plan-served savings are the est-value "
                             f"axis (est_chat_usd), not the savings ledger; booking them here double-counts the same "
                             f"avoided dollars. (guard._RESERVED_SOURCES)")
            return
        conf = CONFIDENCE.get(source, 0.6) if confidence is None else float(confidence)
        cv = max(0.05, min(0.9, 1.0 - conf))
        proj = project if project is not None else budget.resolve__project()
        now = datetime.datetime.now(datetime.timezone.utc)
        db = _savings_db()
        with budget.resolve__lock():
            db.execute("INSERT INTO savings (ts,day,project,source,amount,cv,amount_nano) VALUES (?,?,?,?,?,?,?)",
                       (now.isoformat(timespec="seconds"), now.strftime("%Y-%m-%d"), proj, source, amount, cv,
                        *_savings_nano_amounts(amount)))
            db.commit()
    except Exception as e:
        # Never RAISES (guarding must not break the call path) — but never SILENT either: a swallowed DB write
        # loses a real saving with no trace, the same failure the budget dead-letter closes for spend.
        raise


def _lognormal_cumulants(mu, cv):
    """Cumulants k1..k4 of a lognormal with mean `mu` and CV `cv` (std = cv·mu). w = e^{σ_L²} = 1+cv²."""
    if mu <= 0:
        return (0.0, 0.0, 0.0, 0.0)
    w = 1.0 + cv * cv
    k1 = mu
    k2 = mu * mu * (w - 1.0)                       # variance
    if k2 <= 0:
        return (k1, 0.0, 0.0, 0.0)
    std = math.sqrt(k2)
    skew = (w + 2.0) * math.sqrt(w - 1.0)          # lognormal skewness
    exkurt = w**4 + 2 * w**3 + 3 * w**2 - 6        # lognormal excess kurtosis
    return (k1, k2, skew * std**3, exkurt * k2 * k2)


def by_dims_guarded(since=None):
    """Per (day, project, source): event count + SUMMED cumulants — the additive payload the server rolls up."""
    since = bind_ledger_time_bound(normalize_ledger_time_bound(since, "since", ">=", precision="day"))
    from spendguard.store.spend_search.ledger_read_contracts import LedgerSQLReadRequest
    from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_read_table_exists as ledger_read_table_exists, resolve_stream_ledger_sql as read_ledger_sql
    if not Path(config.db_path()).exists() or not ledger_read_table_exists("savings"):
        return []
    where = "WHERE day >= ?" if since else ""
    args = (since,) if since else ()
    # For fixed CV each cumulant is a coefficient times a power of the
    # positive amount, so grouped power sums preserve all four cumulants.
    # Nonpositive events still count but contribute zero, matching the raw path.
    # Counting non-null amounts retains the raw path's failure on missing data.
    rows = read_ledger_sql(LedgerSQLReadRequest(
        sql=f"SELECT day, COALESCE(project,''), source, cv, COUNT(*), COUNT(amount), "
            f"SUM(CASE WHEN amount > 0 THEN amount ELSE 0 END), "
            f"SUM(CASE WHEN amount > 0 THEN power(amount, 2) ELSE 0 END), "
            f"SUM(CASE WHEN amount > 0 THEN power(amount, 3) ELSE 0 END), "
            f"SUM(CASE WHEN amount > 0 THEN power(amount, 4) ELSE 0 END) "
            f"FROM savings {where} GROUP BY day, COALESCE(project,''), source, cv",
        parameters=args))
    agg = {}
    for row in rows:
        day, proj, source, cv, count, amount_count, *powers = row.values
        if count != amount_count:
            raise ValueError("savings amount is NULL")
        factors = _lognormal_cumulants(1.0, float(cv if cv is not None else 0.3))
        k1, k2, k3, k4 = (factor * float(power) for factor, power in zip(factors, powers))
        a = agg.setdefault((day, proj, source),
                           {"day": day, "project": proj, "source": source, "n": 0, "k1": 0.0, "k2": 0.0, "k3": 0.0, "k4": 0.0})
        a["n"] += count; a["k1"] += k1; a["k2"] += k2; a["k3"] += k3; a["k4"] += k4
    return list(agg.values())


def saved_since(since=None):
    """The guarded-savings running tally since `since`: {by_source, certain, counterfactual, total} in $ (mean).
    Mean = Σ of each event's lognormal k1 (the same additive cumulant the org rollup uses — one distribution, here
    collapsed to per-source means for a local readout). `certain` sums the MEASURED sources (CERTAIN); everything
    else is `counterfactual` — kept SEPARATE so the two are never blurred into one over-confident number. This is a
    THIRD axis (avoided $), never added into real-$ (billed) or est-value (plan)."""
    since = bind_ledger_time_bound(normalize_ledger_time_bound(since, "since", ">=", precision="day"))
    from spendguard.store.spend_search.ledger_read_contracts import LedgerSQLReadRequest
    from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_read_table_exists as ledger_read_table_exists, resolve_stream_ledger_sql as read_ledger_sql
    if not Path(config.db_path()).exists() or not ledger_read_table_exists("savings"):
        per = {}
    else:
        where = "WHERE day >= ?" if since else ""
        parameters = (since,) if since else ()
        rows = read_ledger_sql(LedgerSQLReadRequest(
            SAVED_SINCE_SOURCE_SQL.format(where=where), parameters=parameters))
        per = {row["source"]: float(row["amount"]) for row in rows}
    certain = round(sum(v for s, v in per.items() if s in CERTAIN), 4)
    counterfactual = round(sum(v for s, v in per.items() if s not in CERTAIN), 4)
    return {"by_source": {s: round(v, 4) for s, v in per.items()},
            "certain": certain, "counterfactual": counterfactual, "total": round(certain + counterfactual, 4)}


def savings_crosscheck(baseline_usd, since=None):
    """Cross-check the tally against ground truth WITHOUT a hand-picked verdict: return the FACTS — Σsaved, the
    (real-$ + est-value) baseline, their ratio, and the per-source DECOMPOSITION — and let the reader judge. There
    is no principled fixed cutoff for "too much saved": a single blocked batch can dwarf a low-spend month (21× is
    legitimate), so a magic-threshold 'plausible/implausible' flag would be exactly the hand-picked-number
    anti-pattern this repo forbids. Instead the number is made AUDITABLE — every dollar attributable to a named
    source, so a bogus source is VISIBLE rather than hidden inside a total. `ratio` is None when baseline is 0
    (unjudgeable). The un-regressable guard is decomposition: Σsaved == Σ(by_source)."""
    s = saved_since(since)
    base = float(baseline_usd or 0)
    ratio = (s["total"] / base) if base > 0 else None
    return {"saved": s["total"], "baseline": round(base, 4),
            "ratio": (round(ratio, 2) if ratio is not None else None),
            "by_source": s["by_source"], "certain": s["certain"], "counterfactual": s["counterfactual"]}


# ── per-DECISION ledger (the value proof, and the learner's evidence, from one record) ──────────────────────
# The `savings` table above is the aggregate money axis (Σ avoided $ as a distribution). This table is its
# per-decision twin: one row per SUBSTITUTION — what the caller WOULD have run vs what spendguard chose, and the $
# delta at the tokens actually used. It makes the value PROVABLE (every saved dollar traces to intent +
# requested→chosen model+effort) rather than an anonymous aggregate; it is also exactly the record the learner reads.
# `why` and the bounded `reason_class` are additive columns after the 12 base columns. The read projection must keep
# `why` for local forensics, while only `reason_class` may feed the scrubbed aggregate sent off-device.
_DECISION_COLS = ("ts", "day", "project", "intent", "basis", "requested_model", "requested_effort",
                  "chosen_model", "chosen_effort", "counterfactual_usd", "actual_usd", "saved_usd", "why",
                  "reason_class", "call_id")
_DECISION_REASON_CLASSES = frozenset({"paid-overage-admission", "proactive-shed", "quota-admission",
                                      "best-value", "substitution", "pinned", "other"})


def _decisions_db():
    return config.pooled_ledger_conn('_decisions_db', _ensure_guard_decisions_schema)


def _ensure_guard_decisions_schema(db):
    from ... import routing_audit
    from ...schema_indexes import ensure_ordered_indexes_coverage
    routing_audit.ensure_decisions_call_fk_schema(db, commit=False)
    # forward-only additive column: `why` = the SPECIFIC routing reason ("bandit → codex (gpt-5.6-sol)", "tier-3
    # base fallback", "lane-miss → metered", "best-value") so "why did X run instead of the model requested" is a
    # queryable fact, not only the coarse `basis` (advisor/best-value, which keys the savings tally).
    _have = {r[1] for r in db.execute("PRAGMA table_info(decisions)").fetchall()}
    if "why" not in _have:
        db.execute("ALTER TABLE decisions ADD COLUMN why TEXT")
    if "reason_class" not in _have:
        db.execute("ALTER TABLE decisions ADD COLUMN reason_class TEXT")
    ensure_ordered_indexes_coverage(db, "decisions", (
        (("day", "ts"), False),
    ))
    db.commit()


@best_effort_ledger_function
def record_decision(intent, requested_model, chosen_model, counterfactual_usd, actual_usd, saved_usd,
                    requested_effort=None, chosen_effort=None, basis="advisor", project=None, why=None,
                    reason_class=None, call_id=None):
    """Record ONE routing decision (the value proof + the learner's evidence + the ROUTING PROVENANCE). `why` is the
    SPECIFIC reason the chosen model differs from the requested one (bandit/lane/tier-3/best-value/lane-miss → metered),
    so a cheap-intent-ran-on-an-expensive-model event is queryable and we can improve routing. Never raises — booking
    must not break the call path — but never SILENT: a failed write warns once rather than losing the row."""
    try:
        proj = project if project is not None else budget.resolve__project()
        now = datetime.datetime.now(datetime.timezone.utc)
        db = _decisions_db()
        with budget.resolve__lock():
            cls = reason_class if reason_class in _DECISION_REASON_CLASSES else None
            from ... import routing_audit
            db.execute("INSERT INTO decisions (ts,day,project,intent,basis,requested_model,requested_effort,"
                       "chosen_model,chosen_effort,counterfactual_usd,actual_usd,saved_usd,why,reason_class,call_id,"
                       "counterfactual_usd_nano,actual_usd_nano,saved_usd_nano) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (now.isoformat(timespec="seconds"), now.strftime("%Y-%m-%d"), proj, intent, basis,
                        requested_model, requested_effort, chosen_model, chosen_effort,
                        float(counterfactual_usd) if counterfactual_usd is not None else None,
                        float(actual_usd) if actual_usd is not None else None,
                        float(saved_usd) if saved_usd is not None else None, why, cls,
                        call_id, *routing_audit._decision_nano_amounts(counterfactual_usd, actual_usd, saved_usd)))
            db.commit()
    except Exception:
        raise


def decisions_since(since=None):
    """Per-decision rows since `since` (day, YYYY-MM-DD), newest first — the forensic detail behind the tally."""
    since = bind_ledger_time_bound(normalize_ledger_time_bound(since, "since", ">=", precision="day"))
    from spendguard.store.spend_search.ledger_read_contracts import LedgerSQLReadRequest
    from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_read_table_exists as ledger_read_table_exists, resolve_read_ledger_sql as read_ledger_sql
    if not Path(config.db_path()).exists() or not ledger_read_table_exists("decisions"):
        return []
    where = "WHERE day >= ?" if since else ""
    args = (since,) if since else ()
    rows = read_ledger_sql(LedgerSQLReadRequest(
        sql=f"SELECT {','.join(_DECISION_COLS)} FROM decisions {where} ORDER BY ts DESC",
        parameters=args))
    return [dict(zip(_DECISION_COLS, r.values)) for r in rows]


_stream_decision_aggregate_rows = partial(resolve_stream_decision_aggregate_dicts, columns=_DECISION_COLS)


def decisions_summary(since=None, intent_limit=None):
    """Aggregate the decision rows → {decisions, saved_usd, by_intent:[{intent, decisions, saved_usd}]} — the value
    proof, per intent. Without a limit, Σ(by_intent saved) == saved_usd is the un-regressable completeness check;
    a limit deliberately returns only the highest-saving intent groups while preserving the all-row totals."""
    since = bind_ledger_time_bound(normalize_ledger_time_bound(since, "since", ">=", precision="day"))
    if intent_limit is None:
        by_intent, total, count = {}, 0.0, 0
        for d in _stream_decision_aggregate_rows(since):
            count += 1
            total = _decision_nullable_sum((total, d.get("saved_usd")))
            k = d.get("intent") or "(none)"
            b = by_intent.setdefault(k, {"intent": k, "decisions": 0, "saved_usd": 0.0})
            b["decisions"] += 1
            b["saved_usd"] = _decision_nullable_sum((b["saved_usd"], d.get("saved_usd")))
        for b in by_intent.values():
            b["saved_usd"] = _decision_nullable_round(b["saved_usd"], 4)
        return {"decisions": count, "saved_usd": _decision_nullable_round(total, 4),
                "by_intent": sorted(by_intent.values(), key=lambda x: (x["saved_usd"] is not None, x["saved_usd"] or 0), reverse=True)}
    from spendguard.store.spend_search.ledger_read_contracts import LedgerSQLReadRequest
    from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_read_table_exists as ledger_read_table_exists, resolve_read_ledger_sql as read_ledger_sql
    if not Path(config.db_path()).exists() or not ledger_read_table_exists("decisions"):
        return {"decisions": 0, "saved_usd": 0.0, "by_intent": []}
    total_sql = DECISIONS_SUMMARY_TOTAL_SINCE_SQL if since else DECISIONS_SUMMARY_TOTAL_SQL.format(where="")
    intent_sql = DECISIONS_SUMMARY_INTENT_SINCE_SQL if since else DECISIONS_SUMMARY_INTENT_SQL.format(where="")
    parameters = (since, datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")) if since else ()
    total = read_ledger_sql(LedgerSQLReadRequest(
        total_sql, parameters=parameters))[0]
    ranked = read_ledger_sql(LedgerSQLReadRequest(
        intent_sql, parameters=parameters + (int(intent_limit),),
        row_cap=int(intent_limit)))
    total_saved = total["saved_usd"]
    return {"decisions": int(total["decisions"]), "saved_usd": _decision_nullable_round(total_saved, 4),
            "by_intent": [{"intent": row["intent"], "decisions": int(row["decisions"]),
                           "saved_usd": _decision_nullable_round(
                               row["saved_usd"] if row["saved_usd"] is not None else None, 4)} for row in ranked]}


def _decision_nullable_sum(values):
    values = tuple(values)
    return sum(values) if all(value is not None for value in values) else None


def _decision_nullable_round(value, places):
    return round(float(value), places) if value is not None else None


def _decision_reason_class(d):
    """Return only the bounded, structurally recorded routing class; never inspect free-form `why`."""
    if d.get("reason_class") in _DECISION_REASON_CLASSES:
        return d["reason_class"]
    if d.get("basis") == "best-value":
        return "best-value"
    requested, chosen = d.get("requested_model"), d.get("chosen_model")
    if requested and chosen and requested == chosen:
        return "pinned"
    if requested and chosen and requested != chosen:
        return "substitution"
    return "other"


def decision_rollup(since=None):
    """Bounded, scrubbed routing aggregates (by route+reason) for the org push — distinct from decisions_summary,
    which is the savings-by-intent receipt. No intent/project/time/free-form provenance leaves the client."""
    fields = ("requested_model", "requested_effort", "chosen_model", "chosen_effort")
    groups = {}
    for d in _stream_decision_aggregate_rows(since):
        cls = _decision_reason_class(d)
        key = tuple(d.get(f) for f in fields) + (cls,)
        row = groups.setdefault(key, {**dict(zip(fields, key[:4])), "reason_class": cls, "n": 0,
                                      "billed_usd": 0.0, "counterfactual_usd": 0.0, "savings_usd": 0.0})
        row["n"] += 1
        for field, source in (("billed_usd", "actual_usd"), ("counterfactual_usd", "counterfactual_usd"),
                              ("savings_usd", "saved_usd")):
            row[field] = _decision_nullable_sum((row[field], d.get(source)))
    ordered = sorted(groups.values(), key=lambda r: (-r["n"], str(tuple(r.get(f) for f in fields)),
                                                     r["reason_class"]))
    if len(ordered) > 24:
        kept, remainder = ordered[:23], ordered[23:]
        rollup = {**{f: None for f in fields}, "reason_class": "other", "n": sum(r["n"] for r in remainder),
                  "billed_usd": _decision_nullable_sum(r["billed_usd"] for r in remainder),
                  "counterfactual_usd": _decision_nullable_sum(r["counterfactual_usd"] for r in remainder),
                  "savings_usd": _decision_nullable_sum(r["savings_usd"] for r in remainder)}
        ordered = kept + [rollup]
    for row in ordered:
        for field in ("billed_usd", "counterfactual_usd", "savings_usd"):
            row[field] = _decision_nullable_round(row[field], 6)
    return {"n": sum(r["n"] for r in groups.values()), "by_route": ordered}


# ── shed EFFECTIVENESS (read-side) ───────────────────────────────────────────
# Every plan-admission shed already books a decision row (adapters._book_substitution: substituted_from = the lane's
# model the caller would have run, chosen = the ready alternative, counterfactual_usd = that baseline priced at the
# tokens ACTUALLY used, actual_usd = 0 when served free, why = the admission reason). This reads those rows and
# reports the shed — no new booking in the hot path (no double-count risk). The reason CLASS is parsed from the
# fixed-format string plan_admission._admission_base_reason emits (mechanical extraction of spendguard's own literal,
# not a meaning decision): 'paid-overage' = REAL money avoided (the plan would have billed overage); 'quota'/
# 'proactive' = quota PRESERVED (staying was within plan → $0, so NOT real money — a separate axis, never summed).
_SHED_CLASS = (("plan paid-overage admission", "overage"),
               ("proactive shed", "proactive"),
               ("plan quota admission", "quota"))


def _shed_class(why):
    """The admission class of a decision's `why`, or None if it is not a plan-admission shed (bandit/best-value/tier
    routing). Prefix-matches the literals _admission_base_reason emits — a fixed format, not a judgement."""
    w = str(why or "")
    for prefix, cls in _SHED_CLASS:
        if w.startswith(prefix):
            return cls
    return None


def shed_summary(since=None):
    """Shed effectiveness from the decision ledger: which lanes work was shed OFF, onto which READY lane, how much
    REAL overage $ that avoided, and how much quota it preserved — the proof the shed is working, per route.

    Returns {n_sheds, avoided_overage_usd, quota_preserved_usd, served_free_n, paid_n, by_route:[{from_lane, to_lane,
    class, n, served_free_n, counterfactual_usd}]}. avoided_overage_usd sums ONLY the 'overage' class served free (the
    one case shedding saves REAL money — a plan on paid overage would have billed); quota_preserved_usd sums the
    'quota'/'proactive' classes (est-value moved to another free lane, NOT real money) — kept on a SEPARATE axis so
    the two are never blurred (the same split the cost doctrine requires for billed vs est-value)."""
    def _lane_of(model):
        try:
            return _execution_accessors.resolve__LANES().get(_execution_accessors.resolve_provider_for(model), (None,))[0] or _execution_accessors.resolve_provider_for(model)
        except Exception:
            return model
    by_route, n, avoided, preserved, free_n, paid_n = {}, 0, 0.0, 0.0, 0, 0
    for d in _stream_decision_aggregate_rows(since):
        cls = _shed_class(d.get("why"))
        if cls is None:
            continue
        n += 1
        cf = d.get("counterfactual_usd")
        served_free = d.get("actual_usd") is not None and float(d["actual_usd"]) <= 0.0
        free_n += 1 if served_free else 0
        paid_n += 0 if served_free else 1
        if cls == "overage" and served_free:
            avoided = _decision_nullable_sum((avoided, cf))
        elif cls in ("quota", "proactive"):
            preserved = _decision_nullable_sum((preserved, cf))
        key = (_lane_of(d.get("requested_model")), _lane_of(d.get("chosen_model")), cls)
        b = by_route.setdefault(key, {"from_lane": key[0], "to_lane": key[1], "class": cls,
                                      "n": 0, "served_free_n": 0, "counterfactual_usd": 0.0})
        b["n"] += 1
        b["served_free_n"] += 1 if served_free else 0
        b["counterfactual_usd"] = _decision_nullable_sum((b["counterfactual_usd"], cf))
    for b in by_route.values():
        b["counterfactual_usd"] = _decision_nullable_round(b["counterfactual_usd"], 6)
    return {"n_sheds": n, "avoided_overage_usd": _decision_nullable_round(avoided, 6), "quota_preserved_usd": _decision_nullable_round(preserved, 6),
            "served_free_n": free_n, "paid_n": paid_n,
            "by_route": sorted(by_route.values(), key=lambda x: (x["counterfactual_usd"] is not None, x["counterfactual_usd"] or 0), reverse=True)}
