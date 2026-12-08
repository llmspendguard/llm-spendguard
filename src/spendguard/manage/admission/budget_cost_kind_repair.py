"""Repair legacy ledger rows whose cost kind is evident from their money columns."""

from . import admission_accessors as _admission_accessors


def repair_untyped_cost_kinds(model=None, apply=False, actor="reprice"):
    """Plan or audit-repair untyped rows with an unambiguous populated money axis."""
    from ...ledger import _KIND_TO_USD
    from ...ledger_writer import current_ledger_writer_connection, run_ledger_write
    if current_ledger_writer_connection() is None:
        return run_ledger_write(lambda: repair_untyped_cost_kinds(model, apply, actor))
    led = _admission_accessors.resolve__ledger()
    rows = led.query(where={"model": model} if model else None)
    plan = []
    for row in rows:
        if row.get("cost_type") is not None:
            continue
        eid = row["id"]
        realtime, batch = row.get("realtime_usd"), row.get("batch_usd")
        if any(row.get(col) is not None for col in _KIND_TO_USD.values()
               if col not in ("realtime_usd", "batch_usd")):
            continue
        if realtime is not None and batch is None and not row.get("batch_id"):
            kind, amount = "realtime", realtime
        elif batch is not None and realtime is None:
            kind, amount = "batch", batch
        else:
            continue
        method = "skip" if led._is_locked(row) else "update"
        plan.append({"id": eid, "kind": kind, "amount": amount, "method": method})
        if apply and method == "update":
            led.update(eid, {"cost_type": kind}, actor=actor, reason="repair: unambiguous money axis")
    return plan
