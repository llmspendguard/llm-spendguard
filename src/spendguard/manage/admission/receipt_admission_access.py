"""Call-time access to receipt inputs owned by this context."""


def receipt_flow_project():
    from . import admission_accessors
    return admission_accessors.resolve__project()


def receipt_flow_spent_total():
    from . import admission_accessors
    return admission_accessors.resolve_spent_all_time()


def receipt_snapshot_projects():
    from . import budget
    return budget._ledger().receipt_activity_groups()[0]


def receipt_snapshot_basis(since):
    from . import budget
    return budget.by_basis(since)


def receipt_snapshot_est_records(month_start, month_end):
    from . import budget
    return budget._receipt_snapshot_rollup(month_start, month_end)


def receipt_project_estimate_records(month_start, month_end, project=None):
    """Read estimate cells using the maintained project projection."""
    from . import budget
    with budget.budget_projection_reader() as ledger:
        rows = ledger.receipt_project_estimate_rows(month_start, month_end, project)
        sources = (ledger.receipt_project_estimate_sources(month_start, month_end)
                   if project is not None else {row[0] for row in rows})
        return rows, sources


def receipt_snapshot_intent_days():
    from . import budget
    return budget._ledger().receipt_activity_groups()[1]


def receipt_snapshot_closed_days_ready():
    """Check coverage on a bounded reader before any receipt projections run."""
    from pathlib import Path
    from . import budget
    from spendguard.store import configuration
    from spendguard.store.money_ledger import receipt_closed_days_ready

    if not Path(configuration.db_path()).exists():
        return True
    with budget.budget_projection_reader() as ledger:
        return receipt_closed_days_ready(ledger)
