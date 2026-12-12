"""Project provider batch costs onto reconciliation evidence."""


def project_reconciliation_batch_totals(readable_providers, billed_rows, since, batch_map, fallback):
    prov_by_proj = {}   # (provider, project, day) -> provider $ (evidence-attributed)
    excluded_billed_rows = {"out_of_window": 0}
    for provider in readable_providers:
        for _pn, _model, cost, _it, _ot, day, bid in billed_rows[provider]:
            if (day or "") < since:
                excluded_billed_rows["out_of_window"] += 1
                continue
            proj = (batch_map.get(bid, {}).get("project") or "").lower()
            key = (provider, proj or fallback, day)
            prov_by_proj[key] = prov_by_proj.get(key, 0.0) + cost
    return prov_by_proj, excluded_billed_rows


def write_reconciliation_project_gaps(prov_by_proj, readable_providers, since, budget, partial_provider_truth,
                                      min_project_usd, report_precision, money_precision, min_day_usd):
    prov_proj_total, prov_proj_days = {}, {}
    for (provider, proj, day), pv in prov_by_proj.items():
        key = (provider, proj)
        prov_proj_total[key] = prov_proj_total.get(key, 0.0) + pv
        prov_proj_days.setdefault(key, {})
        prov_proj_days[key][day] = prov_proj_days[key].get(day, 0.0) + pv
    gate_proj_total = {}
    from .reconcile_estimate_stage import iter_reconcile_gate_project_days
    for (provider, proj, _day), gv in iter_reconcile_gate_project_days(
            since, providers=readable_providers, include_provider=True):
        key = (provider, proj)
        gate_proj_total[key] = gate_proj_total.get(key, 0.0) + gv
    budget.resolve_clear_reconciled(since, providers=readable_providers if partial_provider_truth else None)
    provider_total = round(sum(prov_proj_total.values()), 2)   # evidence-based total — same source as the gaps
    local_total = round(sum(gate_proj_total.values()), 2)
    # Cap total reconciled at the ACCOUNT net gap (provider − gate). The per-project positive gaps (provider_proj −
    # gate_proj, negatives dropped) can sum to MORE than the true account gap when a batch is gated under one project
    # key but evidence-attributed to ANOTHER (gate_proj=0 → the full provider $ is written as a reconciled row while
    # the original gate row still stands → DOUBLE-COUNT, total > provider). Scaling the positive gaps down to the
    # account net guarantees gate + reconciled ≤ provider_total. Account-anchored magnitude, evidence-weighted split.
    pos = {key: (pv - gate_proj_total.get(key, 0.0)) for key, pv in prov_proj_total.items()}
    pos = {key: g for key, g in pos.items() if g > min_project_usd}
    scales = _reconciliation_provider_gap_scales(readable_providers, prov_proj_total, gate_proj_total, pos, report_precision)
    gap_usd, gap_rows, by_project = _write_project_gap_days(
        pos, scales, prov_proj_days, budget, min_project_usd, report_precision, money_precision, min_day_usd)
    return provider_total, local_total, gap_usd, gap_rows, by_project


def _write_project_gap_days(pos, scales, prov_proj_days, budget, min_project_usd, report_precision,
                            money_precision, min_day_usd):
    gap_usd = 0.0
    gap_rows = 0
    by_project = {}
    for (provider, proj), gap in pos.items():
        gap = round(gap * scales[provider], money_precision)
        if gap <= min_project_usd:
            continue
        days = prov_proj_days.get((provider, proj), {})
        tot = sum(days.values()) or 1.0
        for day, v in sorted(days.items()):                  # spread the (capped) gap across actual usage days
            share = gap * (v / tot)
            if share > min_day_usd:
                budget.resolve_record_reconciled(day, provider, round(share, money_precision), project=proj)
        gap_usd += gap
        by_project[proj] = round(by_project.get(proj, 0.0) + gap, report_precision)
    gap_rows = len(by_project)  # Historical summary counts projects, not physical provider/day rows.
    return gap_usd, gap_rows, by_project


def _reconciliation_provider_gap_scales(readable_providers, prov_proj_total, gate_proj_total, pos, report_precision):
    scales = {}
    for provider in readable_providers:
        billed_total = sum(pv for key, pv in prov_proj_total.items() if key[0] == provider)
        recorded_total = sum(gv for key, gv in gate_proj_total.items() if key[0] == provider)
        account_net = max(0.0, round(billed_total - recorded_total, report_precision))
        overshoot = round(sum(g for key, g in pos.items() if key[0] == provider), report_precision)
        scales[provider] = (account_net / overshoot) if (overshoot > account_net and overshoot > 0) else 1.0
    return scales
