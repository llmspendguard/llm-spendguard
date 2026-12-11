"""Repair legacy ledger rows whose cost kind is evident from their money columns."""

from . import admission_accessors as _admission_accessors
from . import budget_reattribution as _budget_reattribution


@_budget_reattribution.serialize_ledger_function
def repair_untyped_cost_kinds(model=None, apply=False, actor="reprice"):
    """Plan or audit-repair untyped rows with an unambiguous populated money axis."""
    led = _admission_accessors.resolve__ledger()
    rows = led.untyped_money_axis_candidates(model=model or None)
    plan = []
    for row in rows:
        if row.get("cost_type") is not None:
            continue
        eid = row["id"]
        realtime, batch = row.get("realtime_usd"), row.get("batch_usd")
        if any(row.get(col) is not None for col in _budget_reattribution.USD_COLS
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
