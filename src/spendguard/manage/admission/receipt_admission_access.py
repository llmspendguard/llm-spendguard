"""Call-time access to receipt inputs owned by this context."""


def receipt_flow_project():
    from . import admission_accessors
    return admission_accessors.resolve__project()


def receipt_flow_spent_total():
    from . import admission_accessors
    return admission_accessors.resolve_spent_all_time()


def receipt_snapshot_projects():
    from . import budget
    return budget.all_projects()


def receipt_snapshot_basis(since):
    from . import budget
    return budget.by_basis(since)


def receipt_snapshot_est_records(month_start, month_end):
    from . import budget
    return budget._receipt_snapshot_rollup(month_start, month_end)


def receipt_snapshot_intent_days():
    from . import budget
    from ...store.money_ledger import LLM_USD_COLS
    ledger = budget._ledger()
    rows = ledger.sum_by(["day", "intent"], cols=LLM_USD_COLS, filt=ledger._COUNTABLE)
    result = {}
    for (day, intent), value in rows.items():
        result.setdefault(day, {})[intent or "(unlabelled)"] = {
            "cost": float(value["usd"]), "calls": value["n"]}
    return result
