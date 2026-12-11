"""Own PROVIDER RE-ATTRIBUTION: fix a charge whose recorded provider or key fingerprint disagrees with the model registry, writing the correction and its chained audit row through the ledger handle without destructively mutating the original in place, and snapshotting first through the seam. It reaches budget's engine core (``_ledger`` / raw ``snapshot``) and provider-of resolution through the ``admission_accessors`` resolver seam, and never imports budget."""

from . import admission_accessors as _admission_accessors
from spendguard.generate.execution import execution_accessors as _execution_accessors
from ... import config
from ...ledger_writer import serialize_ledger_function, current_ledger_writer_connection
from ...ledger import to_dec, USD_COLS


def collect_reattribution_provider_fixes(rows):
    """Plan provider corrections from the complete committed rows."""
    fixes = []
    for r in rows:
        prov, model = r.get("provider"), r.get("model")
        true = _admission_accessors.resolve__provider_of(model)
        if prov and true not in (None, "", _admission_accessors.UNKNOWN_PROVIDER, prov):
            fixes.append({"id": r["id"], "model": model, "was": prov, "now": true,
                          "cost": float(sum((to_dec(r.get(c)) for c in USD_COLS), to_dec(0)))})
    return fixes


def reattribute_providers(apply=False, actor="reattribute_providers"):
    """Find (and optionally correct) charges whose `provider` disagrees with the model registry.

    WHY THIS IS A FUNCTION AND NOT A ONE-OFF SCRIPT. The gate inferred a charge's vendor with
    `"anthropic" if model.startswith("claude") else "openai"`, so every OpenAI-COMPATIBLE vendor was
    recorded as OpenAI: measured, 695 rows and $30.26 of Moonshot and z.ai spend sat on the OpenAI line.
    `saas reconcile` compares the ledger to provider billing PER PROVIDER, so one line was over-attributed
    by exactly what the others were missing, and the leak verdict drawn from them was wrong twice over.
    The inference is fixed, but a ledger that cannot repair its own history is not an accounting record —
    and the same class of drift will happen again the next time a vendor is added.

    DRY BY DEFAULT. Returns what it WOULD change; `apply=True` writes. Every correction is journalled to
    spend_audit with the old and new value, because a silent restatement is indistinguishable from the
    error it corrects — and in a forensic tool the correction has to be as visible as the mistake."""
    led = _admission_accessors.resolve__ledger()
    return apply_planned_reattribution(led, apply, actor)


@serialize_ledger_function
def apply_planned_reattribution(led, apply, actor):
    """Plan complete provider and fingerprint changes on the writer connection."""
    connection = current_ledger_writer_connection(led.db_path)
    if connection.in_transaction:
        raise RuntimeError("reattribution requires an unoccupied ledger transaction")
    original_rows = connection.execute("SELECT * FROM spend_events ORDER BY id").fetchall()
    all_rows = [led._row(row) for row in original_rows]
    rows = [r for r in all_rows if r.get("model")]     # every spend_events row carrying a model
    fixes = collect_reattribution_provider_fixes(rows)
    # A KEY FINGERPRINT THAT BELONGS TO THE WRONG VENDOR IS WORSE THAN NONE. These rows were stamped with
    # the fingerprint of the provider they were MIS-labelled as, so after the vendor is corrected the row
    # reads "moonshot spend, served by an OpenAI key" — a contradiction that looks like a finding. We cannot
    # recover which key really served a past call, so it becomes EMPTY, which this column already defines as
    # unknown. Restoring the current key's fingerprint instead would assert that today's key served a call
    # made before it existed.
    _wrong_fp = {f["was"]: config.key_fingerprint(f["was"]) for f in fixes}
    unjournalled = []
    projected_rows = {r["id"]: dict(r) for r in all_rows}
    for fix in fixes:
        projected = projected_rows[fix["id"]]
        projected["provider"] = fix["now"]
        wrong_fp = _wrong_fp.get(fix["was"]) or ""
        if wrong_fp and projected.get("key_fp") == wrong_fp:
            projected["key_fp"] = ""
    # SECOND PASS: a fingerprint that belongs to a DIFFERENT vendor than the row's.
    #
    # Separate from the vendor fix above because it outlives it: rows corrected in an EARLIER run still
    # carry the fingerprint they were stamped with while mis-labelled, so a row reads "moonshot spend,
    # served by an OpenAI key". Checking the whole table each time makes the repair idempotent and catches
    # rows this run did not touch. Which key really served a past call is not recoverable, so it becomes
    # EMPTY — the value this column already defines as unknown. Writing today's key instead would assert
    # that it served a call made before it existed.
    known = {fp: vendor for vendor in _execution_accessors.PROVIDERS if (fp := config.key_fingerprint(vendor))}
    stale = [{"id": row["id"], "provider": row["provider"], "key_fp": fp, "belongs_to": known[fp]}
             for row in projected_rows.values() if (fp := row.get("key_fp")) in known
             and row.get("provider") not in (None, "", known[fp])]
    if apply and (fixes or stale):
        _admission_accessors.resolve_snapshot(reason=f"reattribute-{actor}")
        connection.execute("BEGIN IMMEDIATE")
        current_rows = connection.execute("SELECT * FROM spend_events ORDER BY id").fetchall()
        if [tuple(row) for row in current_rows] != [tuple(row) for row in original_rows]:
            connection.rollback()
            raise RuntimeError("reattribution change set changed during snapshot; retry")
        for f in fixes:
            changes = {"provider": f["now"], "key_fp": projected_rows[f["id"]]["key_fp"]}
            led.update(f["id"], changes, actor=actor, pass_="reattribute",
                       reason=f"model {f['model']} is served by {f['now']}, not {f['was']}")
        for st in stale:
            # A prior provider correction may already have cleared this fingerprint.
            led.update(st["id"], {"key_fp": ""}, actor=actor, pass_="reattribute",
                       reason=f"fingerprint belongs to {st['belongs_to']}, not {st['provider']}")
    return {"n": len(fixes), "usd": round(sum(f["cost"] for f in fixes), 4), "applied": bool(apply),
            "by_move": _count_moves(fixes), "fixes": fixes[:20], "unjournalled": unjournalled,
            "stale_key_fp": len(stale)}


def _count_moves(fixes):
    out = {}
    for f in fixes:
        k = f"{f['was']}->{f['now']}"
        out[k] = {"rows": out.get(k, {}).get("rows", 0) + 1,
                  "usd": round(out.get(k, {}).get("usd", 0.0) + f["cost"], 4)}
    return out
