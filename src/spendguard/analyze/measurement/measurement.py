"""measurement — receipts for a JUDGED number (bakeoff/eval good_rate): the MEASUREMENT twin of the spend receipt.

A *reading* is one judged number plus the full provenance needed to reproduce or compare it: the judge mix (the
models that ACTUALLY judged), the sample, the rubric. Each reading carries a citable `reading_id` and an
`instrument_id` = hash(intent + kind + judge_mix + aggregation + sample_hash + rubric_hash + candidates). Two
readings that share an `instrument_id` are COMPARABLE — the same ruler. See docs/MEASUREMENT_RECEIPTS.md.

Zero spend: `record_reading` STAMPS what a run already produced; `reconstruct` rebuilds a best-effort reading for a
PAST run from the `calls` corpus — and marks the judge `unknown` (it was never stamped before receipts existed),
never a guess. "Cannot tell" is not "clean."
"""
from spendguard.store.call_corpus import read_compressed_recover_sample

from ...capability_cli_parsing import add_registered_cli_argument
import json
import logging
import sqlite3
import time
from decimal import Decimal, localcontext

from ... import config
from ...money_scale import real_usd_to_nano_usd, nano_usd_to_usd, assert_nano_total_matches


def _backfill_measurement_nano_columns(connection):
    conversion_gaps = []
    for storage_row_id, reading_id, raw_amount in connection.execute(
            "SELECT rowid,reading_id,spend_usd FROM measurements"):
        try:
            nano_amount = None if raw_amount is None else real_usd_to_nano_usd(raw_amount)
        except (ValueError, TypeError, OverflowError) as conversion_error:
            conversion_gaps.append(((storage_row_id, reading_id), str(conversion_error)))
            continue
        connection.execute("UPDATE measurements SET spend_usd_nano=? WHERE rowid=?",
                           (nano_amount, storage_row_id))
    if conversion_gaps:
        raise ValueError(f"measurement_nano_invalid_amount_gap count={len(conversion_gaps)} "
                         f"rows={conversion_gaps!r}")
    nano_total = sum(row[0] for row in connection.execute(
        "SELECT spend_usd_nano FROM measurements WHERE spend_usd_nano IS NOT NULL"))
    converted_total = sum(real_usd_to_nano_usd(row[0]) for row in connection.execute(
        "SELECT spend_usd FROM measurements WHERE spend_usd IS NOT NULL"))
    # Integer accumulation then Decimal scaling is exact regardless of ambient
    # Decimal precision or SQLite SUM integer overflow.
    assert_nano_total_matches(nano_total, nano_usd_to_usd(converted_total),
                              tolerance_usd='0', label='measurements.spend_usd')
    float_total = connection.execute("SELECT SUM(spend_usd) FROM measurements").fetchone()[0]
    # Nano is more precise than the historical binary-float SUM; this delta is
    # informational only, never the equality gate above.
    exact_usd = nano_usd_to_usd(nano_total)
    historical_usd = Decimal(str(float_total or 0))
    with localcontext() as delta_context:
        carry_digits = 2
        delta_context.prec = (max(exact_usd.adjusted(), historical_usd.adjusted())
                              - min(exact_usd.as_tuple().exponent, historical_usd.as_tuple().exponent)
                              + carry_digits)
        delta = exact_usd - historical_usd
    logging.getLogger(__name__).info("measurements_nano_float_sum_delta delta_usd=%s", delta)


def _ensure_measurement_nano_schema(connection):
    connection.execute("SAVEPOINT measurement_nano_schema")
    try:
        existing_columns = {row[1] for row in connection.execute("PRAGMA table_info(measurements)")}
        if "spend_usd_nano" not in existing_columns:
            connection.execute("ALTER TABLE measurements ADD COLUMN spend_usd_nano INTEGER")
            _backfill_measurement_nano_columns(connection)
        connection.execute("RELEASE SAVEPOINT measurement_nano_schema")
    except BaseException:
        connection.execute("ROLLBACK TO SAVEPOINT measurement_nano_schema")
        connection.execute("RELEASE SAVEPOINT measurement_nano_schema")
        raise
    connection.commit()


def _measurements_db():
    """The measurements store — a DEDICATED sqlite file, isolated from the money ledger (receipts are reconstructable
    from the corpus, so they need none of the ledger's backup/snapshot discipline)."""
    con = sqlite3.connect(str(config.HOME / "measurements.sqlite"))
    con.execute("""CREATE TABLE IF NOT EXISTS measurements(
        reading_id TEXT PRIMARY KEY, instrument_id TEXT, parent_id TEXT, ts REAL, intent TEXT, kind TEXT,
        judge_mix TEXT, judge_basis TEXT, judge_pinned INTEGER, aggregation TEXT, sample_ids TEXT, sample_hash TEXT,
        n INTEGER, rubric TEXT, rubric_hash TEXT, candidates TEXT, values_json TEXT, spend_usd REAL, sg_version TEXT)""")
    try:
        _ensure_measurement_nano_schema(con)
    except BaseException:
        con.close()
        raise
    con.execute("CREATE INDEX IF NOT EXISTS idx_meas_instrument ON measurements(instrument_id)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_meas_intent ON measurements(intent, ts)")
    con.commit()
    return con


def _meas_bytes(*parts):
    """The ONE input encoding for every measurement id: each part \\x00-prefixed (domain separation, so a multi-part
    join is unambiguous) then UTF-8 with errors='replace'. Both _meas_sha (instrument/sample/reading ids) and item_id
    build from this, so they cannot drift."""
    return b"".join(("\x00" + str(p)).encode("utf-8", "replace") for p in parts)


def _meas_sha(*parts):
    # full 64-char SHA-256 hex of the domain-separated parts — unchanged output, now via the shared primitive.
    return config.content_hash(_meas_bytes(*parts), 64)


def item_id(text):
    """The canonical content id for ONE sample item (a prompt) — a stable hash, so the sample is pinned compactly and
    a rerun can re-match the SAME items from the corpus by id rather than by fragile position. 16 hex chars; a length
    change re-keys stored sample_ids, so it stays fixed (see config.content_hash)."""
    return config.content_hash(_meas_bytes(text), 16)


def sample_hash(sample_ids):
    """Order-independent hash of the sample — so the SAME set of items keys the same, regardless of draw order."""
    return _meas_sha(*sorted(str(s) for s in (sample_ids or [])))[:24]


def rubric_hash(rubric):
    """Hash of the judging rubric (its prompt + schema). A changed rubric is a changed instrument, so it belongs in
    the identity — comparability breaks even on the same model when the question changes."""
    return _meas_sha(json.dumps(rubric, sort_keys=True, default=str))[:24]


def instrument_id(intent, kind, judge_mix, aggregation, s_hash, r_hash, candidates):
    """The RULER's identity: same value ⇒ two readings are comparable. Deliberately excludes the value and the date
    (those are the result, not the instrument). judge_mix + candidates are order-normalised."""
    return "in_" + _meas_sha(intent, kind, ",".join(sorted(judge_mix or [])), aggregation, s_hash, r_hash,
                        ",".join(sorted(candidates or [])))[:24]


def _sg_version():
    # The version of the CODE running (SSOT: spendguard._version), so a reading is tagged with the version that
    # produced it — NOT importlib.metadata, which under an editable install returns the frozen install-time version
    # and would mis-tag a reading with a stale version (see _version.py / warden 2026-09-25).
    try:
        from ..._version import __version__
        return __version__
    except Exception:
        return "?"


def record_reading(*, intent, kind, judge_mix, sample_ids, rubric, candidates, values,
                   aggregation="single", judge_basis="served", judge_pinned=False, spend_usd=0.0,
                   parent_id=None, ts=None):
    """Persist ONE reading (a judged number + its provenance) and return its reading_id. Zero spend — it stamps a
    completed run. `judge_mix` = the judge model(s); `judge_basis` says what that list MEANS — 'served' (captured
    from what actually ran) vs 'configured' (the resolved config judge, which the bandit could have swapped unless
    pinned) — so a reader is never misled about whether it is what ran. `values` = {candidate: good_rate | {...}}.
    `ts` is stamped by the caller at call time."""
    # This reading timestamp is persisted.
    ts = time.time() if ts is None else float(ts)
    jm = sorted(set(judge_mix or []))
    s_hash, r_hash = sample_hash(sample_ids), rubric_hash(rubric)
    iid = instrument_id(intent, kind, jm, aggregation, s_hash, r_hash, candidates or [])
    rid = "rd_" + _meas_sha(iid, ts, json.dumps(values, sort_keys=True, default=str))[:24]
    # The fixed signature rejects derived spend_usd_nano keyword arguments.
    stored_spend_usd = float(spend_usd or 0.0)
    stored_spend_usd_nano = real_usd_to_nano_usd(stored_spend_usd)
    con = _measurements_db()
    con.execute("INSERT OR REPLACE INTO measurements "
                "(reading_id,instrument_id,parent_id,ts,intent,kind,judge_mix,judge_basis,judge_pinned,"
                "aggregation,sample_ids,sample_hash,n,rubric,rubric_hash,candidates,values_json,spend_usd,"
                "sg_version,spend_usd_nano) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid, iid, parent_id, ts, intent, kind, json.dumps(jm), judge_basis, 1 if judge_pinned else 0,
                 aggregation, json.dumps(list(sample_ids or [])), s_hash, len(sample_ids or []),
                 json.dumps(rubric, default=str), r_hash, json.dumps(sorted(candidates or [])),
                 json.dumps(values, default=str), stored_spend_usd, _sg_version(), stored_spend_usd_nano))
    con.commit()
    con.close()
    return rid


_COLS = ("reading_id", "instrument_id", "parent_id", "ts", "intent", "kind", "judge_mix", "judge_basis",
         "judge_pinned", "aggregation", "sample_ids", "sample_hash", "n", "rubric", "rubric_hash", "candidates",
         "values", "spend_usd", "sg_version")
_SELECT = ("SELECT reading_id,instrument_id,parent_id,ts,intent,kind,judge_mix,judge_basis,judge_pinned,aggregation,"
           "sample_ids,sample_hash,n,rubric,rubric_hash,candidates,values_json,spend_usd,sg_version FROM measurements")


def _row_to_reading(row):
    d = dict(zip(_COLS, row))
    for k in ("judge_mix", "sample_ids", "rubric", "candidates", "values"):
        try:
            d[k] = json.loads(d[k]) if d[k] is not None else None
        except (ValueError, TypeError):
            pass
    d["judge_pinned"] = bool(d.get("judge_pinned"))
    return d


def get_reading(reading_id):
    con = _measurements_db()
    try:
        row = con.execute(_SELECT + " WHERE reading_id=?", (reading_id,)).fetchone()
    finally:
        con.close()
    return _row_to_reading(row) if row else None


def list_readings(intent=None, limit=25):
    con = _measurements_db()
    try:
        q, args = _SELECT, ()
        if intent:
            q += " WHERE intent=?"
            args = (intent,)
        q += " ORDER BY ts DESC LIMIT ?"
        rows = con.execute(q, args + (int(limit),)).fetchall()
    finally:
        con.close()
    return [_row_to_reading(r) for r in rows]


def reconstruct_reading(intent):
    """Best-effort reading for a PAST bakeoff of `intent`, rebuilt from the `calls` corpus (caller='bakeoff'). Recovers
    candidates, good_rate, N and the date range — but the JUDGE is 'unknown': it was never stamped before receipts
    existed, and an unstamped judge is an absence of evidence, NEVER a guessed model. This is the RECONSTRUCT
    identity applied to a measurement; going forward, record_reading stamps the real judge so inspect shows it."""
    from spendguard.store.spend_search.ledger_read_accessors import resolve_stream_bakeoff_measurements as read_bakeoff_measurements
    rows = read_bakeoff_measurements(intent)
    per, tmin, tmax = {}, None, None
    for row in rows:
        model, quality, ts = row.values
        d = per.setdefault(model, {"good": 0, "labeled": 0})
        d["labeled"] += 1
        if quality == "good":
            d["good"] += 1
        if ts is not None:
            tmin = ts if tmin is None else min(tmin, ts)
            tmax = ts if tmax is None else max(tmax, ts)
    if not per:
        return None
    values = {m: {"good": v["good"], "labeled": v["labeled"],
                  "good_rate": (v["good"] / v["labeled"] if v["labeled"] else None)} for m, v in per.items()}
    return {"intent": intent, "kind": "bakeoff", "reconstructed": True,
            "judge_mix": None, "judge_note": "unknown — not stamped before measurement receipts existed",
            "candidates": sorted(per), "values": values, "n_labeled": sum(v["labeled"] for v in per.values()),
            "date_range": [tmin, tmax]}


def inspect(reading_id):
    """A stored reading by id, or None. For a PAST run with no stored receipt, use reconstruct_reading(intent) —
    inspect never invents a judge for an unstamped number."""
    return get_reading(reading_id)


def _good_rate(reading, candidate):
    v = (reading.get("values") or {}).get(candidate)
    return v.get("good_rate") if isinstance(v, dict) else v


def compare(a_id, b_id):
    """$0 DRIFT-FLAG: are two readings COMPARABLE — same instrument_id (same judge + sample + rubric + candidates)?
    If so, the per-candidate delta; if not, WHY the ruler changed. So a time series is never silently continued
    across an instrument change: a 0.88→0.85 that is really 'different judge' is named, not read as a quality drop."""
    a, b = get_reading(a_id), get_reading(b_id)
    if not a or not b:
        return {"error": "one or both readings not found (%s, %s)" % (a_id, b_id)}
    comparable = a["instrument_id"] == b["instrument_id"]
    # `drift` = STRUCTURED codes for what changed (branchable by a caller/test); `reasons` = the human phrasing.
    drift, reasons = [], []
    if not comparable:
        if sorted(a["judge_mix"] or []) != sorted(b["judge_mix"] or []):
            drift.append("judge")
            reasons.append("judge %s → %s" % (a["judge_mix"], b["judge_mix"]))
        if a["rubric_hash"] != b["rubric_hash"]:
            drift.append("rubric")
            reasons.append("rubric changed")
        if a["sample_hash"] != b["sample_hash"]:
            drift.append("sample")
            reasons.append("sample changed")
        if sorted(a["candidates"] or []) != sorted(b["candidates"] or []):
            drift.append("candidates")
            reasons.append("candidates changed")
    delta = None
    if comparable:
        delta = {}
        for c in (a["candidates"] or []):
            ra, rb = _good_rate(a, c), _good_rate(b, c)
            delta[c] = {"from": ra, "to": rb,
                        "delta": (None if ra is None or rb is None else round(rb - ra, 4))}
    return {"comparable": comparable, "baseline": a_id, "candidate_reading": b_id, "drift": drift,
            "note": ("same instrument — comparable" if comparable
                     else "DIFFERENT instrument — NOT comparable to the baseline; this is a re-baseline, not a series point"),
            "reasons": reasons, "delta": delta,
            "caveat": ("a single rerun carries the judge's own noise — a small delta may not be significant; "
                       "rerun again for a spread" if comparable else None)}


def _recover_sample(intent, sample_ids):
    """Recover the ACTUAL prompts for a reading's sample (stored as item_id content-hashes) from the corpus, so a
    rerun replays the SAME items. Returns (prompts_in_order, missing_ids). A missing id = that item is no longer
    recorded → the sample cannot be fully reproduced, and the caller must re-baseline rather than pretend."""
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
    from spendguard.store.call_corpus import decompress_retained_text
    # callio's OWN connection (the call_io table lives in config.db_path(), where record_io_sample writes) — never a
    # hand-rolled path, so a rerun reads exactly what the corpus stored. A real DB failure PROPAGATES; it is not
    # masked as 'nothing recovered' (which would mis-report a broken corpus as 'sample_unreproducible').
    with config.ledger_op('callio', _call_corpus_accessors.resolve__ensure_callio_schema) as con:
        indexes = {row[1] for row in con.execute("PRAGMA index_list(call_io)")}
        if sample_ids and "idx_io_intent_item" not in indexes:
            raise RuntimeError("sample recovery awaits call_io search index maintenance")
        by_id = {}
        for sid in set(sample_ids or []):
            cursor = read_compressed_recover_sample(con, (intent, sid))
            for (stored,) in cursor:
                prompt = decompress_retained_text(stored)
                if prompt:
                    by_id[sid] = prompt
        # Never decompress an unbounded legacy corpus on a request. The background owner
        # fills metadata in bounded batches; report that gap rather than a false absence.
        if any(sid not in by_id for sid in (sample_ids or [])) and con.execute(
                "SELECT 1 FROM call_io WHERE intent IS ? AND prompt_length IS NULL LIMIT 1", (intent,)
        ).fetchone():
            raise RuntimeError("sample recovery awaits call_io metadata backfill")
    prompts, missing = [], []
    for sid in (sample_ids or []):
        (prompts.append(by_id[sid]) if sid in by_id else missing.append(sid))
    return prompts, missing


def rerun(reading_id, *, budget_usd=None, same_sample=True):
    """Re-run a reading's INSTRUMENT — same judge (pinned), same sample, same rubric — for a COMPARABLE number.
    ESTIMATE-FIRST: no budget_usd → returns the estimate only (0 spend); with it, bakeoff refuses over budget before
    spending. Records a CHILD reading (parent=reading_id) and reports the delta vs the baseline + whether the
    instrument reproduced. same_sample=False re-baselines on a FRESH sample with the same judge (tracks the
    population — a NEW instrument, flagged as such by compare). Rerun re-judges → it SPENDS."""
    r = get_reading(reading_id)
    if not r:
        return {"reason": "no_reading",
                "error": "no stored reading %r — for a past run try `measurement reconstruct <intent>`" % reading_id}
    if r.get("kind") != "bakeoff":
        return {"reason": "unsupported_kind",
                "error": "rerun currently supports bakeoff readings (this one is kind=%r)" % r.get("kind")}
    judge = (r.get("judge_mix") or [None])[0]
    prompts, missing = (None, [])
    if same_sample:
        prompts, missing = _recover_sample(r["intent"], r.get("sample_ids") or [])
        if missing:
            return {"reason": "sample_unreproducible", "baseline": reading_id,
                    "error": "cannot reproduce %d/%d sample items from the corpus (no longer recorded) — the SAME "
                    "sample is unavailable, so a comparable rerun is impossible. Use same_sample=False to re-baseline "
                    "on a fresh sample (same judge, a NEW instrument)." % (len(missing), len(r.get("sample_ids") or []))}
    from . import measurement_accessors
    res = measurement_accessors.resolve_bakeoff(
        r["intent"], candidates=r.get("candidates"), prompts=prompts, judge_model=judge,
        parent_reading=reading_id, run=(budget_usd is not None), budget_usd=budget_usd)
    if budget_usd is None:
        return {"estimate": res, "baseline": reading_id, "pinned_judge": judge,
                "note": "estimate only — pass budget_usd to actually rerun this instrument (it re-judges → spends)."}
    if res.get("refused") or res.get("error"):
        return {"reason": "bakeoff_refused", "error": res.get("error") or res.get("note"), "baseline": reading_id}
    child = res.get("reading_id")
    return {"reading_id": child, "baseline": reading_id, "pinned_judge": judge,
            "comparison": (compare(reading_id, child) if child else None),
            "note": "rerun recorded — `measurement compare %s %s` shows the delta on the same instrument."
                    % (reading_id, child)}


def cmd(argv=None):
    """`spendguard measurement <inspect|list|reconstruct> …` — read the judge mix / sample / rubric behind a number."""
    import argparse
    ap = argparse.ArgumentParser(prog="spendguard measurement",
                                 description="Inspect the reproducible provenance of a judged number.")
    sub = ap.add_subparsers(dest="op", required=True)
    p_i = sub.add_parser("inspect", help="show a stored reading by id")
    add_registered_cli_argument(p_i, 'measurement/measurement.cmd/p_i/reading_id')
    p_l = sub.add_parser("list", help="list recent readings")
    add_registered_cli_argument(p_l, 'measurement/measurement.cmd/p_l/--intent')
    add_registered_cli_argument(p_l, 'measurement/measurement.cmd/p_l/--limit', type=int)
    p_r = sub.add_parser("reconstruct", help="best-effort reading for a PAST bakeoff intent (judge=unknown)")
    add_registered_cli_argument(p_r, 'measurement/measurement.cmd/p_r/intent')
    p_rr = sub.add_parser("rerun", help="re-run a reading's instrument (same judge/sample/rubric) for a comparable number")
    add_registered_cli_argument(p_rr, 'measurement/measurement.cmd/p_rr/reading_id')
    add_registered_cli_argument(p_rr, 'measurement/measurement.cmd/p_rr/--budget', type=float)
    add_registered_cli_argument(p_rr, 'measurement/measurement.cmd/p_rr/--fresh')
    p_c = sub.add_parser("compare", help="drift-flag: are two readings comparable (same instrument)? show the delta")
    add_registered_cli_argument(p_c, 'measurement/measurement.cmd/p_c/baseline')
    add_registered_cli_argument(p_c, 'measurement/measurement.cmd/p_c/candidate')
    a = ap.parse_args(argv)
    if a.op == "inspect":
        r = inspect(a.reading_id)
        if not r:
            print(json.dumps({"error": f"no stored reading {a.reading_id!r} — for a past run try "
                              "`spendguard measurement reconstruct <intent>` (judge will be 'unknown')"}))
            return 1
        print(json.dumps(r, indent=1, default=str))
        return 0
    if a.op == "list":
        print(json.dumps(list_readings(intent=a.intent, limit=a.limit), indent=1, default=str))
        return 0
    if a.op == "reconstruct":
        r = reconstruct_reading(a.intent)
        print(json.dumps(r or {"error": f"no recorded bakeoff rows for intent {a.intent!r}"}, indent=1, default=str))
        return 0 if r else 1
    if a.op == "rerun":
        r = rerun(a.reading_id, budget_usd=a.budget, same_sample=not a.fresh)
        print(json.dumps(r, indent=1, default=str))
        return 1 if r.get("error") else 0
    if a.op == "compare":
        r = compare(a.baseline, a.candidate)
        print(json.dumps(r, indent=1, default=str))
        return 1 if r.get("error") else 0
    return 1
