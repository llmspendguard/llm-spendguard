"""Raw SQL reference for synthetic receipt fixtures; imports no receipt implementation."""
from decimal import Decimal

NANODOLLARS_PER_DOLLAR = Decimal(1_000_000_000)
ORACLE_MANAGED_SOURCE_FAMILIES = frozenset({'codex', 'claude-code', 'claude-ai'})
ORACLE_PROVIDER_RECONCILIATION_MARKER = '(provider-batch)'


def sql_receipt_fixture_tallies(connection, projects, windows, *, plan_usd=0.0, plan_assumed=True, estimate_source_family="other", estimate_source_families=None):
    """Compute all project receipt axes from the fixture's raw events and calls."""
    estimate_source_families = estimate_source_families or {}
    api_rows, external, estimates, global_estimates = {}, {}, {}, {}
    reconciliation = {}
    sources = set()
    for name, since in windows.items():
        api_rows[name] = dict(connection.execute(
            "SELECT project_primary, SUM(COALESCE(batch_usd_nano,0)+COALESCE(realtime_usd_nano,0)) "
            "FROM spend_events WHERE day>=? AND COALESCE(is_meta,0)=0 "
            "AND COALESCE(reconciled,0)=0 AND COALESCE(cost_basis,'')!='reconstructed' "
            "AND COALESCE(status,'') NOT IN ('void','reversed') GROUP BY project_primary", (since,)))
        reconciliation[name] = {project: (positive, negative, count) for project, positive, negative, count in connection.execute(
            "SELECT project_primary, SUM(CASE WHEN COALESCE(batch_usd_nano,0) + COALESCE(realtime_usd_nano,0)>0 "
            "THEN COALESCE(batch_usd_nano,0) + COALESCE(realtime_usd_nano,0) ELSE 0 END), "
            "SUM(CASE WHEN COALESCE(batch_usd_nano,0) + COALESCE(realtime_usd_nano,0)<0 "
            "THEN COALESCE(batch_usd_nano,0) + COALESCE(realtime_usd_nano,0) ELSE 0 END), COUNT(*) "
            "FROM spend_events WHERE day>=? AND COALESCE(is_meta,0)=0 AND reconciled=1 "
            "AND recon_marker=? AND COALESCE(status,'') NOT IN ('void','reversed') "
            "GROUP BY project_primary", (since, ORACLE_PROVIDER_RECONCILIATION_MARKER))}
        daily = connection.execute(
            "SELECT day, SUM(COALESCE(external_usd_nano,0)) FROM spend_events WHERE day>=? "
            "AND COALESCE(is_meta,0)=0 AND COALESCE(cost_basis,'')!='unpriced' "
            "AND COALESCE(status,'') NOT IN ('void','reversed') GROUP BY day", (since,))
        external[name] = round(sum(float(Decimal(nano) / NANODOLLARS_PER_DOLLAR) for _, nano in daily), 6)
        rows = connection.execute(
            "SELECT source, day, team, project_primary, SUM(COALESCE(est_chat_usd_nano,0)) "
            "FROM spend_events WHERE day>=? AND est_chat_usd IS NOT NULL AND billed=0 "
            "AND COALESCE(is_meta,0)=0 AND COALESCE(status,'') NOT IN ('void','reversed') "
            "GROUP BY source,day,org,team,project_primary,cost_basis", (since,))
        totals, total = {}, 0.0
        for source, _day, team, project, nanos in rows:
            sources.add(estimate_source_families.get(source, estimate_source_family))
            amount = float(Decimal(nanos) / NANODOLLARS_PER_DOLLAR)
            total += amount
            for key in {(team or '').strip().lower(), (project or '').strip().lower()}:
                totals[key] = totals.get(key, 0.0) + amount
        estimates[name], global_estimates[name] = totals, total
    token_rows = connection.execute(
        "SELECT project_primary, SUM(COALESCE(in_tok,0)), SUM(COALESCE(cache_read_tok,0)), "
        "SUM(COALESCE(cache_write_tok,0)) FROM spend_events WHERE day>=? "
        "AND COALESCE(reconciled,0)=0 AND COALESCE(status,'') NOT IN ('void','reversed') "
        "GROUP BY project_primary", (windows['month'],))
    tokens = {project: (inputs, reads, writes) for project, inputs, reads, writes in token_rows}
    has_calls = connection.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='calls'").fetchone()[0]
    settlements = {}
    if has_calls:
        for name, since in windows.items():
            settlements[name] = {project: (count, floor / float(NANODOLLARS_PER_DOLLAR))
                for project, count, floor in connection.execute(
                    "SELECT project, COUNT(*), SUM(COALESCE(input_cost_floor_nano,0)) FROM calls "
                    "WHERE ts>=? AND settlement_complete=0 GROUP BY project", (since,))}
    result = {}
    for project in projects:
        coverage = next((settlements.get(name, {}).get(project) for name in windows
                         if settlements.get(name, {}).get(project)), None)
        api = {name: float(Decimal(rows.get(project, 0)) / NANODOLLARS_PER_DOLLAR)
               for name, rows in api_rows.items()}
        gaps = []
        if coverage:
            count, floor = coverage
            reason = (f"LedgerSettlementIncomplete: Calls ledger has {count} incomplete settlements; "
                      f"known input-cost floor {floor!r}; total spend and output tokens are unknown")
            gaps.append(f"CAPTURE GAP: ledger read unavailable: {reason}")
            api = dict.fromkeys(windows)
        month_coverage = settlements.get('month', {}).get(project)
        if month_coverage:
            count, floor = month_coverage
            gaps.append(f"INCOMPLETE SETTLEMENT: {count} calls have unreported output usage; "
                        f"known input-cost floor ${floor:,.2f}; total cost remains unknown (excluded from settled totals)")
        ev = None
        if sources:
            without_writer = sorted(sources - ORACLE_MANAGED_SOURCE_FAMILIES)
            ev = {name: estimates[name].get(project.strip().lower(), 0.0) for name in windows}
            ev.update(asof=windows['today'], stale=False, stale_sources=[],
                      no_writer={source: windows['today'] for source in without_writer})
            gaps.extend(f"{source}: no writer, last stamped {windows['today']}" for source in without_writer)
        shares = {name: ((ev or {}).get(name, 0) / value if value else 0.0)
                  for name, value in global_estimates.items()}
        if any(external.values()) and any(external[name] and not global_estimates[name] for name in windows):
            raise ValueError("fixture requires a fresh estimate basis for external allocation")
        ext = {name: value * shares[name] for name, value in external.items()} if any(external.values()) else None
        sub = plan_usd * shares['month']
        inputs, reads, writes = tokens.get(project, (0, 0, 0))
        total = inputs + reads + writes
        cache = {'input_tok': total, 'cache_read_tok': reads, 'cache_write_tok': writes,
                 'cache_read_share': reads / total if total else 0.0,
                 'cache_write_share': writes / total if total else 0.0}
        cell = {'api': api, 'actual': api.copy(), 'remote': None, 'external': ext,
                'subscription': sub, 'subscription_assumed': plan_assumed, 'est_value': ev,
                'gaps': gaps, 'input_cache': cache,
                'real_month': (api['month'] or 0) + sub + ((ext or {}).get('month') or 0)}
        if api['month'] is None:
            cell['real_month_excludes'] = ['API (unavailable)']
        if not coverage and any(project in reconciliation[name] for name in windows):
            provenance = {}
            for name in windows:
                positive, negative, count = reconciliation[name].get(project, (0, 0, 0))
                provider = float(Decimal(positive or 0) / NANODOLLARS_PER_DOLLAR)
                over = float(abs(Decimal(negative or 0)) / NANODOLLARS_PER_DOLLAR)
                provenance[name] = {'reconciled_provider': provider, 'over_attribution': over,
                                    'reconciliation_count': count, 'gate_recorded': api[name],
                                    'api_total': api[name] + provider - over}
            cell['api_provenance'] = provenance
        if ev and ev['month'] > 0 and sub:
            cell.update(plan_usd=sub, plan_assumed=plan_assumed, plan_mult=ev['month'] / sub)
        result[project] = cell
    return result
