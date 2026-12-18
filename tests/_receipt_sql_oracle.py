"""Independent oracle for the deliberately settled, API-only scale fixture."""
from decimal import Decimal

NANODOLLARS_PER_DOLLAR = Decimal(1_000_000_000)


def sql_receipt_fixture_tallies(connection, projects, windows):
    """Build expected receipt cells directly from raw ledger SQL, without production tally code."""
    unsupported = connection.execute(
        "SELECT COUNT(*) FROM spend_events WHERE COALESCE(external_usd_nano,0) != 0 "
        "OR COALESCE(reconciled,0) != 0 OR COALESCE(est_chat_usd_nano,0) != 0"
    ).fetchone()[0]
    has_calls = connection.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='calls'").fetchone()[0]
    incomplete = (connection.execute("SELECT COUNT(*) FROM calls WHERE settlement_complete=0").fetchone()[0]
                  if has_calls else 0)
    if unsupported or incomplete:
        raise ValueError("oracle requires settled API-only fixture with no plan estimates")
    grouped = {}
    for name, since in windows.items():
        grouped[name] = dict(connection.execute(
            "SELECT project_primary, SUM(COALESCE(batch_usd_nano,0)+COALESCE(realtime_usd_nano,0)) "
            "FROM spend_events WHERE day>=? AND COALESCE(is_meta,0)=0 "
            "AND COALESCE(reconciled,0)=0 AND COALESCE(cost_basis,'')!='reconstructed' "
            "AND COALESCE(status,'') NOT IN ('void','reversed') GROUP BY project_primary", (since,)))
    token_rows = connection.execute(
        "SELECT project_primary, SUM(COALESCE(in_tok,0)), SUM(COALESCE(cache_read_tok,0)), "
        "SUM(COALESCE(cache_write_tok,0)) FROM spend_events WHERE day>=? "
        "AND COALESCE(reconciled,0)=0 AND COALESCE(status,'') NOT IN ('void','reversed') "
        "GROUP BY project_primary", (windows['month'],))
    tokens = {project: (inputs, reads, writes) for project, inputs, reads, writes in token_rows}
    result = {}
    for project in projects:
        api = {name: float(Decimal(rows.get(project, 0)) / NANODOLLARS_PER_DOLLAR)
               for name, rows in grouped.items()}
        inputs, reads, writes = tokens.get(project, (0, 0, 0))
        total = inputs + reads + writes
        cache = {'input_tok': total, 'cache_read_tok': reads, 'cache_write_tok': writes,
                 'cache_read_share': reads / total if total else 0.0,
                 'cache_write_share': writes / total if total else 0.0}
        result[project] = {'api': api, 'actual': api.copy(), 'remote': None, 'external': None,
                           'subscription': 0.0, 'subscription_assumed': True, 'est_value': None,
                           'gaps': [], 'input_cache': cache, 'real_month': api['month']}
    return result
