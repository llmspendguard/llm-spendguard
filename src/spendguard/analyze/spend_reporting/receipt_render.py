"""Pure receipt rendering and scope aggregation over tally data and live state."""
from __future__ import annotations

import json
import os
from typing import Optional

from .receipt_tally import (
    _asof_label as _asof_label,
    _basis_line as _basis_line,
    _est_by_source as _est_by_source,
    _est_cells as _est_cells,
    _est_tree as _est_tree,
    _lane_activity as _lane_activity,
    _money as _money,
    _pct as _pct,
    _plan_label as _plan_label,
    _quarantine_lines as _quarantine_lines,
    _receipt_est_records as _receipt_est_records,
    _routed_lane_value as _routed_lane_value,
    _tok as _tok,
    _truncated_lines as _truncated_lines,
    _unpriced_lines as _unpriced_lines,
    _windows as _windows,
    tally as tally,
)
from ... import config


_PREFIX = "spendguard ▸ "
_INDENT = " " * len("spendguard ▸ ")            # align continuation lines under the first
_PROJECTS_PER_TEAM = 6


def _gate_blocks_line():
    """Make the test-first ENFORCEMENT visible (spec §9): this-month counts of blocked / would-block / overridden
    bulk runs from gate_blocks.jsonl. Returns a line, or None if there's nothing to show (no events / no file)."""
    try:
        import time as _t
        path = os.path.join(os.path.dirname(config.db_path()), "gate_blocks.jsonl")
        if not os.path.exists(path):
            return None
        mstart = _t.mktime(_t.strptime(_t.strftime("%Y-%m-01"), "%Y-%m-%d"))
        c = {"blocked": 0, "would-block": 0, "override": 0}
        with open(path) as _f:                        # `with`, not a bare open(): the receipt runs every turn, so a
            for ln in _f:                             # leaked handle here accumulates against the file each session
                o = json.loads(ln)
                if (o.get("ts") or 0) >= mstart and o.get("decision") in c:
                    c[o["decision"]] += 1
        return (("test-first gate (mo): %d blocked · %d would-block · %d overridden"
                 % (c["blocked"], c["would-block"], c["override"])) if any(c.values()) else None)
    except Exception as error:
        from .receipt_section_output import ReceiptSectionUnavailable
        unavailable = ReceiptSectionUnavailable(error)
        return f"test-first gate unavailable: {unavailable.reason} (count unknown)"


def _lane_seg(t: dict) -> str:
    """Compact 'which plan served the work' segment: 'codex 12× · gemini 3×' — the subscription lanes that actually
    ran spendguard's own prompts this month ($0 billed). '' when none (or only pre-migration unknown-lane rows)."""
    from .receipt_section_output import ReceiptSectionUnavailable
    la = t.get("lanes") or {}
    if isinstance(la, ReceiptSectionUnavailable):
        return f"unavailable: {la.reason}"
    if isinstance(la, dict) and "error" in la:
        return f"unavailable: {la['error']}"
    if isinstance(la, dict) and "unavailable" in la:
        return f"unavailable: {la['unavailable']}"
    act = sorted(((ln, d) for ln, d in la.items() if ln and ln != "?"), key=lambda kv: -kv[1].get("calls", 0))
    return " · ".join(f"{ln} {d['calls']}×" for ln, d in act[:4])


def _queue_seg():
    """Return the durable queue backlog segment."""
    from ... import lane_queue
    return lane_queue.queue_receipt_segment()


def _receipt_external_unavailable_lines(external):
    from .receipt_section_output import ReceiptSectionUnavailable
    if isinstance(external, ReceiptSectionUnavailable):
        return [f"External unavailable: {external.reason}"]
    return []


def _tally_lines(t: dict) -> list:
    """The running-tally line(s). HARD RULE: REAL $ (money out the door) is shown as NAMED components — API
    (per-token) + Subscription (flat plan fee) + Remote (GPU/compute) + External (MCP/tool + external APIs, only when
    present) — then est-value (plan usage, NOT billed) on a SEPARATE line after '::'. The two axes are never combined
    into one number (that mixed total is the confusion this exists to prevent)."""
    from .receipt_display_components import _receipt_reconciliation_lines
    from .receipt_unavailable_components import _receipt_current_caption_value, _receipt_estimate_is_available
    from .receipt_section_output import ReceiptSectionUnavailable
    api = t.get("api") or t.get("actual") or {}
    rem = t.get("remote") or {}
    external = t.get("external")
    ext = {} if isinstance(external, ReceiptSectionUnavailable) else (external or {})
    sub = t.get("subscription") or 0
    am, rm, xm = api.get("month"), rem.get("month"), ext.get("month")
    real = (am or 0) + (sub or 0) + (rm or 0) + (xm or 0)
    parts = [f"API {_money(am)}"]
    if sub:
        parts.append(f"subs {_money(sub)}{'*' if t.get('subscription_assumed') else ''}")
    parts.append(f"remote {_money(rm)}" if rm is not None else "remote —")
    if xm:                                             # external (MCP/tool/API) — shown only when there IS such spend
        parts.append(f"external {_money(xm)}")
    extra = "" if (am is None) else f"  (billed; API today {_money(api.get('today'))} · 7d {_money(api.get('week'))})"
    from .receipt_unavailable_components import _receipt_component_unavailable_suffix
    exclusion = _receipt_component_unavailable_suffix(t)
    lines = [f"real $ this month: {_money(real)}  =  " + "  +  ".join(parts) + extra + exclusion]
    from .receipt_unavailable_components import _receipt_current_component_lines
    lines += _receipt_current_component_lines(t)
    lines += _receipt_reconciliation_lines(t)
    ev = t.get("est_value")
    if _receipt_estimate_is_available(ev):
        asof, caption_errors = _receipt_current_caption_value(lambda: _asof_label(ev))
        lines += caption_errors
        mult = f"  →  {t['plan_mult']:.0f}× the subscription" if t.get("plan_mult") else ""
        lines.append(f":: est sub value (plan usage, NOT billed){asof}: month {_money(ev.get('month'))}"
                     f" · today {_money(ev.get('today'))} · 7d {_money(ev.get('week'))}{mult}")
    cache_line, cache_errors = _receipt_current_caption_value(lambda: _cache_split_line(t), "Input cache split")
    lines += [cache_line] if cache_line else cache_errors
    seg = _lane_seg(t)
    if seg:                                        # WHICH plan served spendguard's own work — the inline lane visibility
        lines.append(f":: lanes serving your work (mo): {seg}  ($0 billed — a plan served these, not the metered API)")
    try:
        import spendguard.manage.admission.admission_accessors as plan_admission
        risky = [r for r in plan_admission.resolve_risks() if r.get("at_risk")]
        for r in risky:
            pct = r.get("remaining_pct")
            why = "PAID OVERAGE" if r.get("paid_overage") else (f"{pct}% remaining" if pct is not None else "remaining unknown")
            lines.append(f":: PLAN RISK 🔴 {r['lane']} {why} — discretionary calls reroute or refuse")
    except Exception as error:
        unavailable = ReceiptSectionUnavailable(error)
        lines.append(f":: PLAN RISK ⚪ UNKNOWN — admission state unavailable: {unavailable.reason}")
    gb = _gate_blocks_line()
    if gb:
        lines.append(gb)
    ha = _lane_health_alert()                          # a lane/API down (from the last check) surfaces in EVERY receipt
    if ha:
        lines.append(ha)
    from ... import reliability
    lines.append(":: " + reliability.launchd_receipt_health())
    return lines


def _cache_split_line(t: dict) -> str:
    """The monthly input-cache axes, kept named and separate; absence is stated instead of invented as 0%/0%."""
    from .receipt_section_output import ReceiptSectionUnavailable
    cache = t.get("input_cache") or {}
    if isinstance(cache, ReceiptSectionUnavailable):
        return cache
    if not (cache.get("cache_read_tok") or cache.get("cache_write_tok")):
        return ":: input cache split (mo): no measured token data for this scope"
    return ":: input cache split (mo): read %s (%.1f%%) · write %s (%.1f%%) · total input %s" % (
        _tok(cache.get("cache_read_tok")), 100 * cache.get("cache_read_share", 0),
        _tok(cache.get("cache_write_tok")), 100 * cache.get("cache_write_share", 0),
        _tok(cache.get("input_tok")))


def _lane_health_alert():
    """The lane-health alert line (a lane/API is UNREACHABLE per the last reliability check), or None. $0 — reads
    the cached health state, so a red lane surfaces in every conversation's receipt without a new sweep. NEVER
    raises: a receipt must not break over a health read."""
    try:
        from ... import reliability
        return reliability.health_alert()
    except Exception as error:
        from .receipt_section_output import ReceiptSectionUnavailable
        unavailable = ReceiptSectionUnavailable(error)
        return f"lane health unavailable: {unavailable.reason} (count unknown)"


def render_tally(t: Optional[dict] = None) -> str:
    t = t or tally()
    scope = f"[{t['scope']}] " if t.get("scope") else ""
    return _PREFIX + scope + ("\n" + _INDENT).join(_tally_lines(t))


def _project_for_cwd(cwd):
    from .receipt_scope_discovery import _receipt_discover_cwd_project
    return _receipt_discover_cwd_project(cwd, config)


def _k(x: Optional[float]) -> str:
    if x is None:
        return "—"
    return f"${x / 1000:.1f}k" if x >= 1000 else f"${x:.0f}"


def render_line(t: Optional[dict] = None, *, reliability_health=None) -> str:
    """One compact status-bar line — REAL $ (API + subs + remote + external) then est-value, SEPARATE, never summed."""
    from .receipt_display_components import _receipt_reconciliation_line
    from .receipt_section_output import ReceiptSectionUnavailable
    from .receipt_unavailable_components import _receipt_component_unavailable_suffix, _receipt_estimate_line_suffix, _receipt_input_cache_failure_suffix
    t = t or tally()
    api = t.get("api") or t.get("actual") or {}
    rem = t.get("remote") or {}
    external = t.get("external")
    ext = {} if isinstance(external, ReceiptSectionUnavailable) else (external or {})
    sub = t.get("subscription") or 0
    real = (api.get("month") or 0) + (sub or 0) + ((rem.get("month")) or 0) + ((ext.get("month")) or 0)
    scope = f"[{t['scope']}] " if t.get("scope") else ""
    bits = [f"API {_k(api.get('month'))}"]
    provenance_line = _receipt_reconciliation_line(t)
    if provenance_line:
        bits[0] += f" ({provenance_line})"
    if sub:
        bits.append(f"subs {_k(sub)}")
    if rem.get("month") is not None:
        bits.append(f"remote {_k(rem.get('month'))}")
    if ext.get("month"):                            # external (MCP/tool/API) — only when there IS such spend
        bits.append(f"external {_k(ext.get('month'))}")
    s = f"◈ {scope}real {_k(real)}/mo = " + " + ".join(bits)
    s += _receipt_component_unavailable_suffix(t)
    ev = t.get("est_value")
    s += _receipt_estimate_line_suffix(ev, _k)
    cache = t.get("input_cache") or {}
    s += _receipt_input_cache_failure_suffix(cache)
    if cache.get("input_tok"):
        s += "  ::  cache read %.1f%% · write %.1f%%" % (100 * cache.get("cache_read_share", 0),
                                                           100 * cache.get("cache_write_share", 0))
    seg = _lane_seg(t)
    if seg:                                        # the every-turn Stop-hook line: name the plan(s) that served work
        s += f"  · lanes: {seg} ($0)"
    if t.get("gaps"):
        s += "  · " + " | ".join(t["gaps"])
    if reliability_health is None:
        from ... import reliability
        reliability_health = reliability.launchd_receipt_health()
    if reliability_health:
        s += "  · " + reliability_health
    return s


def _receipt_scope_admission_accessors():
    import spendguard.manage.admission.admission_accessors as budget
    return budget


def _conv_repos(conv=None, cwd=None):
    from .receipt_scope_discovery import _receipt_discover_conversation_repos
    return _receipt_discover_conversation_repos(conv, cwd, _project_for_cwd, _receipt_scope_admission_accessors)


def _all_repos():
    from .receipt_scope_discovery import _receipt_discover_all_repos
    return _receipt_discover_all_repos(_receipt_est_records, _receipt_scope_admission_accessors)


def _sum_repos(repos):
    am = em = 0.0
    for r in repos:
        t = tally(project=r)
        am += (t.get("actual") or {}).get("month") or 0
        em += (t.get("est_value") or {}).get("month") or 0
    return {"actual_month": am, "est_month": em}


def _month_total(t):
    return ((t.get("actual") or {}).get("month") or 0) + ((t.get("est_value") or {}).get("month") or 0)


def _est_breakdown(repo):
    """{project: {"month": m}} — est-value cells under `repo` (matched as a team OR project name), aggregated by
    project. The per-project detail `_breakdown_line` renders; empty (→ no breakdown line) when there's no finer
    split (e.g. `repo` already IS the leaf project, or an actual-$-only repo with no est-value cells)."""
    from .receipt_unavailable_components import _receipt_project_est_breakdown
    return _receipt_project_est_breakdown(repo, _est_cells)


def receipt_project_breakdown(repo, top, read_breakdown, indent, format_value):
    """One indented line of a repo's top classified PROJECTS by month plan-value — the agentic breakdown under the
    repo rollup. Empty when the repo has no project detail (e.g. an actual-$-only repo)."""
    bd = read_breakdown(repo)
    items = sorted(((p, w.get("month") or 0) for p, w in bd.items() if p and p != repo), key=lambda x: -x[1])
    items = [(p, m) for p, m in items if m > 0][:top]
    if not items:
        return None
    return indent + "  └ " + " · ".join(f"{p} {format_value(m)}" for p, m in items)

def _breakdown_line(repo, top=4):
    return receipt_project_breakdown(repo, top, _est_breakdown, _INDENT, _k)

def _render_scope(scope_all=False, conv=None, cwd=None, line=False, top=12, breakdown=True):
    """Contextual receipt, REPO > PROJECT: COLLAPSED (default) = this conversation's repo(s); EXPANDED (--all) =
    every repo RANKED by month spend (top `top` + tail summarized). Each repo is a rollup line; underneath, its
    classified-project breakdown (the agentic detail) — unless `line`/breakdown is off."""
    from .receipt_scope_discovery import _receipt_scope_unavailable_line
    render = render_line if line else render_tally

    def block(repo):
        out = [render(tally(project=repo))]
        if breakdown:
            bl = _breakdown_line(repo)
            if bl:
                out.append(bl)
        return out

    if scope_all:
        repos = _all_repos()
        failure = _receipt_scope_unavailable_line(repos)
        if failure:
            return render(tally()) + "\n" + failure
        ranked = sorted(((r, tally(project=r)) for r in repos), key=lambda rt: -_month_total(rt[1]))
        ranked = [rt for rt in ranked if _month_total(rt[1]) > 0]            # drop $0 buckets
        parts = []
        for r, _t in ranked[:top]:
            parts += block(r)
        rest = ranked[top:]
        if rest:
            am = sum((t.get("actual") or {}).get("month") or 0 for _, t in rest)
            em = sum((t.get("est_value") or {}).get("month") or 0 for _, t in rest)
            parts.append(f"{_INDENT}▸ + {len(rest)} smaller repos: billed {_k(am)}/mo · plan {_k(em)}/mo")
        parts.append(render({**tally(), "scope": "all repos"}))
        return "\n".join(parts)
    # collapsed: this conversation's repo(s) + the rest summarized
    shown = _conv_repos(conv, cwd)
    failure = _receipt_scope_unavailable_line(shown)
    if failure:
        return render(tally()) + "\n" + failure
    if not shown:
        return render(tally())
    parts = []
    for r in shown:
        parts += block(r)
    repos = _all_repos()
    failure = _receipt_scope_unavailable_line(repos)
    if failure:
        return "\n".join(parts + [failure])
    hidden = [r for r in repos if r not in set(shown)]
    if hidden:
        h = _sum_repos(hidden)
        parts.append(f"{_INDENT}▸ + {len(hidden)} more repos: billed {_k(h['actual_month'])}/mo · "
                     f"plan {_k(h['est_month'])}/mo  — `spendguard receipt --all`")
    return "\n".join(parts)


def _conv_org():
    """The org this conversation/connection belongs to (the repo's .spendguard.json org) — the default tree scope."""
    try:
        from ...egress import saas_accessors
        return (saas_accessors.resolve_saas_connection().get("org") or "").strip().lower() or None
    except Exception as error:
        from .receipt_section_output import ReceiptSectionUnavailable
        return ReceiptSectionUnavailable(error)


def _two_axis_table(t: dict, failures=None) -> list:
    """The two axes as a TABLE — `Actual $` and `Est value $` in SEPARATE columns. Each row sits in ONE column (the
    other shows —); the columns total INDEPENDENTLY and are NEVER added into one number. This is the hard rule: an
    est-value row is $0 in the Actual column, so the two can never be silently mixed."""
    from .receipt_display_components import _receipt_reconciliation_lines
    from .receipt_section_output import _receipt_axis_header, _receipt_section_value, _receipt_tail_components
    from .receipt_unavailable_components import _receipt_axis_exclusions
    failures = failures if failures is not None else []
    from ... import lane_queue
    tail_result, tail_errors = _receipt_section_value(
        "Receipt details", lambda: _receipt_tail_components(
            lane_queue, failures, (_basis_line, _unpriced_lines, _truncated_lines, _quarantine_lines)),
        failures, ([], []))
    tail, exclusions = tail_result
    caption, caption_errors = _receipt_section_value(
        "Plan usage caption", lambda: _asof_label(t.get("est_value") or {}), failures, "")
    header, errors = _receipt_section_value(
        "Spend table", lambda: _receipt_axis_header({**t, "receipt_exclusions": exclusions},
                                                    lambda _ev: caption, _money, _plan_label, _receipt_axis_exclusions), failures, None)
    out, asof, assumed, sub = header if header is not None else (errors, None, False, None)
    out += caption_errors
    lines, errors = _receipt_section_value("Reconciliation", lambda: _receipt_reconciliation_lines(t), failures, [])
    out += lines + errors
    # The as-of / STALE caption belongs to the EST-VALUE column only. Actual $ is read live from the ledger on
    # every render; hanging a staleness marker off TOTAL would smear the est-value cache's age onto numbers that
    # are current, which is its own kind of lie.
    if asof:
        out.append(f"Plan usage{asof}")
    if assumed:
        out.append(f"* subscription is an ASSUMED default ({_money(sub)}), not a measured charge — set yours with "
                   f"`spendguard config set subscription.plan_usd <amount>`")
    # Full est-value per lane, followed by WHICH lanes served spendguard's own routed work this month.
    _activity, errors = _receipt_section_value("Lane activity", _lane_activity, failures, {})
    out += errors
    by_lane, errors = _receipt_section_value("Routed lane value", _routed_lane_value, failures, {})
    out += errors
    # Routed calls are only the work spendguard dispatched, not the host lane's full ledger value.
    # The est-value source family total owns this display, including the explicit other bucket.
    sources, errors = _receipt_section_value("Source lane value", _est_by_source, failures, {})
    out += errors
    lane_lines, errors = _receipt_section_value(
        "Lane values", lambda: _receipt_lane_value_lines(by_lane, sources), failures, [])
    out += lane_lines + errors
    segment, errors = _receipt_section_value("Serving lanes", lambda: _lane_seg(t), failures, "")
    out += errors
    if segment:
        out.append(f"lanes serving spendguard's work (mo): {segment}  ($0 billed — plan-served, not the metered API)")
    from .receipt_unavailable_components import _receipt_component_unavailable_lines
    out += _receipt_component_unavailable_lines(t, failures)
    out += tail + tail_errors
    return out



def _receipt_lane_value_lines(by_lane, sources):
    """Render lane values separately from the table and later sections."""
    out = []
    for source, windows in sources.items():
        if source not in by_lane or by_lane[source] is not None:
            by_lane[source] = windows["month"]
    lanes_ev = sorted(by_lane.items(), key=lambda x: (x[1] is None, -(x[1] or 0), x[0]))
    if lanes_ev:
        out.append("Plan value by lane (mo): " + " · ".join(
            f"{s} {_money(m)}" if m is not None else f"{s} unknown" for s, m in lanes_ev))
    return out


def receipt_render_project_tally(snapshot, project):
    """Read the current project cell from the maintained rollups."""
    from ...store.money_ledger import ReceiptRollupNotReady, require_ready_receipt_rollups
    from .receipt_tally import receipt_grouped_project_tallies, receipt_project_failure_payload
    try:
        with require_ready_receipt_rollups():
            global_estimate = (snapshot.get("tally") or {}).get("est_value")
            return receipt_grouped_project_tallies([project], selected_project=project,
                                                  global_estimate=global_estimate)[project]
    except ReceiptRollupNotReady as error:
        return receipt_project_failure_payload(error)


def render_materialised_receipt_tree(snapshot, scope_org=None, project=None):
    """Build the receipt from background aggregates without invoking live readers."""
    from .receipt_display_components import _receipt_reconciliation_lines
    from .receipt_section_output import _receipt_axis_header, _receipt_tree_attribution
    from .receipt_unavailable_components import _receipt_axis_exclusions, _receipt_component_unavailable_lines

    pending = None
    t = receipt_render_project_tally(snapshot, project) if project else snapshot.get("tally")
    if project and isinstance(t, dict) and "error" in t:
        pending = f"Project {project} pending: {t['error']}"
        t = snapshot.get("tally")
        project = None
    parts = [_PREFIX + "spend this month" + (f" [{project}]" if project else "")]
    if pending:
        parts.append(_INDENT + pending)
    if not isinstance(t, dict) or "error" in t:
        reason = t.get("error") if isinstance(t, dict) else None
        parts.append(_INDENT + (f"Spend tally unavailable: {reason}" if reason else "Spend tally not yet computed"))
        return "\n".join(parts)
    diagnostics = snapshot.get("diagnostics") or {}
    if project:
        from .receipt_tally import _asof_label
        diagnostics = {**diagnostics, "savings": _saved_lines(t),
                       "estimate_caption": _asof_label(t.get("est_value") or {})}
    label = diagnostics.get("plan_label")
    label = label if isinstance(label, str) else "subscription (not yet computed)"
    caption = diagnostics.get("estimate_caption")
    caption = caption if isinstance(caption, str) else ""
    exclusions = diagnostics.get("exclusions") or []
    header, asof, assumed, sub = _receipt_axis_header(
        {**t, "receipt_exclusions": exclusions}, lambda _ev: caption, _money, lambda: label,
        _receipt_axis_exclusions)
    lines = header + _receipt_reconciliation_lines(t)
    if asof:
        lines.append(f"Plan usage{asof}")
    if assumed:
        lines.append(f"* subscription is an ASSUMED default ({_money(sub)}), not a measured charge — set yours with "
                     "`spendguard config set subscription.plan_usd <amount>`")
    routed = diagnostics.get("routed_lane_value")
    sources = diagnostics.get("est_by_source")
    if isinstance(routed, dict) and "error" not in routed and isinstance(sources, dict) and "error" not in sources:
        if project:
            lines.append("Lane values below cover all projects")
        lines += _receipt_lane_value_lines(dict(routed), sources)
    else:
        lines.append("Lane values not yet computed")
    segment = _lane_seg(t)
    if segment:
        lines.append(f"lanes serving spendguard's work (mo): {segment}  ($0 billed — plan-served, not the metered API)")
    lines += _receipt_component_unavailable_lines(t, [])
    for key, name in (("tail", "Receipt details"), ("savings", "Savings"),
                      ("intent_family_lines", "Intent family caps")):
        value = diagnostics.get(key)
        if project and key == "tail" and isinstance(value, list) and value:
            lines.append("Receipt details below cover all projects")
        lines += value if isinstance(value, list) else [f"{name} not yet computed"]
    lines += list(t.get("gaps") or [])
    cache_line = _cache_split_line(t)
    if cache_line:
        lines.append(cache_line)
    parts += [_INDENT + line for line in lines]
    cells = snapshot.get("est_cells")
    if not isinstance(cells, list):
        parts.append(_INDENT + "Est value tree not yet computed")
    else:
        tree = _est_tree(scope_org, repo=project, cells=cells)
        if tree:
            parts += _receipt_tree_attribution(tree, _INDENT, _k, _PROJECTS_PER_TEAM)
    return "\n".join(parts)

def _saved_lines(t: dict) -> list:
    from ... import guard
    from .receipt_display_components import _receipt_guarded_savings_lines
    return _receipt_guarded_savings_lines(t, guard)


def _render_tree_with_failures(scope_org=None, project=None, failures=None) -> str:
    """The receipt: the two-axis Actual$ | Est-value$ TABLE, then the ORG → TEAM → PROJECT est-value tree (the
    attribution, matching the server). `scope_org` limits to one org (None = all orgs)."""
    from .receipt_section_output import _receipt_section_value
    failures = failures if failures is not None else []
    t, tally_errors = _receipt_section_value("Spend tally", lambda: tally(project=project), failures, None)
    scope_label = f" [{project}]" if project else ""
    parts = [_PREFIX + "spend this month" + scope_label]
    parts += [_INDENT + ln for ln in tally_errors]
    if t is not None:
        table, errors = _receipt_section_value("Spend table", lambda: _two_axis_table(t, failures), failures, [])
        parts += [_INDENT + ln for ln in table + errors]
    t = t or {}
    gaps, errors = _receipt_section_value("Gaps", lambda: list(t.get("gaps") or []), failures, [])
    parts += [_INDENT + gap for gap in gaps + errors]
    cache_line, errors = _receipt_section_value("Cache split", lambda: _cache_split_line(t), failures, None)
    if tally_errors:
        cache_line = ":: input cache split (mo): cache split could not be read"
    if cache_line:
        parts.append(_INDENT + cache_line)
    parts += [_INDENT + line for line in errors]
    savings, errors = _receipt_section_value("Savings", lambda: _saved_lines(t), failures, [])
    parts += [_INDENT + ln for ln in savings + errors]      # 3rd axis: guarded savings (avoided $) — never summed in
    from spendguard.manage.admission import intent_family_budget_lines
    family_lines, family_errors = _receipt_section_value("Intent family caps", intent_family_budget_lines, failures, [])
    parts += family_lines + family_errors
    tree, errors = _receipt_section_value("Est value tree", lambda: _est_tree(scope_org, repo=project), failures, {})
    parts += errors
    if not tree:
        return "\n".join(parts)
    from .receipt_section_output import _receipt_tree_attribution
    attribution, errors = _receipt_section_value(
        "Attribution tree", lambda: _receipt_tree_attribution(tree, _INDENT, _k, _PROJECTS_PER_TEAM), failures, [])
    parts += attribution + errors
    return "\n".join(parts)


def render_tree(scope_org=None, project=None) -> str:
    """Render the materialised receipt tree for API callers."""
    from .receipt_snapshot_reader import read_receipt_render_snapshot, receipt_snapshot_freshness
    from .receipt_tally import _receipt_aggregate_cache_path
    snapshot = read_receipt_render_snapshot(_receipt_aggregate_cache_path())
    if snapshot is None:
        return "Receipt not yet computed"
    result = render_materialised_receipt_tree(snapshot, scope_org, project)
    return result + "\n" + receipt_snapshot_freshness(snapshot)[0]


def render_flow(flow: dict, lvl: str, t: Optional[dict] = None) -> str:
    intent = flow.get("intent") or "(flow)"
    n = flow.get("n") or 0
    head = f"{_PREFIX}{intent} · {n} call{'' if n == 1 else 's'}"
    if n or flow.get("in_tok") is not None or flow.get("out_tok") is not None:
        head += f" · in {_tok(flow.get('in_tok'))} / out {_tok(flow.get('out_tok'))}"
    est, act = flow.get("est"), flow.get("actual")
    incomplete_count = flow.get("incomplete_count") or 0
    if incomplete_count and not act:
        act = None                                       # nothing measured yet is not a measured zero
    if est is not None:
        head += f" · est {_money(est)} → actual {_money(act)}{_pct(est, act)}"
    else:
        head += f" · actual {_money(act)}"
    if incomplete_count:
        head += (f" · INCOMPLETE: {incomplete_count} calls, estimated at no more than "
                 f"{_money(flow.get('unfinished_estimated_usd'))} (an estimate, not in actual)")
    # `t if t is not None`, NOT `t or tally()`: emit_flow passes a PROJECT-SCOPED tally; when that scope is legitimately
    # empty ({}), `t or tally()` discarded it and showed the UNSCOPED all-project totals instead. None = "no tally passed".
    parts = [head] + [_INDENT + ln for ln in _tally_lines(t if t is not None else tally())]
    if lvl == "verbose":
        tip = _learned_tip(intent)
        if tip:
            from .receipt_section_output import ReceiptSectionUnavailable, _RECEIPT_SECTION_FAILURES
            if isinstance(tip, ReceiptSectionUnavailable):
                failures = _RECEIPT_SECTION_FAILURES.get()
                if failures is not None:
                    failures.append(tip)
                parts.append(_INDENT + f"tip unavailable: {tip.reason} (count unknown)")
            else:
                parts.append(_INDENT + f"tip: {tip}")
        if flow.get("caller"):
            parts.append(_INDENT + f"↳ {flow['caller']}")
    return "\n".join(parts)


def _learned_tip(intent: Optional[str]):
    """A relevant learned insight for this intent, if the advisor has one cheaply. Best-effort; None otherwise."""
    try:
        from ... import learn
        fn = getattr(learn, "quick_tip", None)
        if fn:
            return fn(intent)
    except Exception as error:
        from .receipt_section_output import ReceiptSectionUnavailable
        return ReceiptSectionUnavailable(error)
    return None
