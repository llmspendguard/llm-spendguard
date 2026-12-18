"""Independent output of receipt sections and their failures."""
from contextvars import ContextVar
from ...egress import ReceiptSectionUnavailable, RECEIPT_ERROR_DISPLAY_LENGTH as _RECEIPT_ERROR_DISPLAY_LENGTH, receipt_error_display as _receipt_error_display  # noqa: F401


_RECEIPT_SECTION_FAILURES = ContextVar("receipt_section_failures", default=None)
_RECEIPT_LEDGER_ABSENT = ContextVar("receipt_ledger_absent", default=False)


def read_receipt_install_settings(settings_path):
    """Read existing host settings without substituting an empty configuration."""
    import json
    try:
        return json.loads(settings_path.read_text())
    except Exception as error:
        return ReceiptSectionUnavailable(error)


def emit_tree_receipt_sections(scope, project, read_tree, render_tree, residency_lines):
    """Print independent receipt sections and report incompleteness in the output."""
    failures = []
    scope, project = _receipt_scope_inputs(scope, project, failures)
    if scope:
        tree, errors = _receipt_section_value("Receipt tree", lambda: read_tree(scope), failures, None)
        for line in errors:
            print(line)
        if not errors and not tree:
            scope = None
    try:
        token = _RECEIPT_SECTION_FAILURES.set(failures)
        try:
            print(render_tree(scope_org=scope, project=project))
        finally:
            _RECEIPT_SECTION_FAILURES.reset(token)
    except Exception as error:
        unavailable = ReceiptSectionUnavailable(error)
        failures.append(unavailable)
        print(f"Receipt tree unavailable: {unavailable.reason} (count unknown)")
    from ...store.spend_search import print_lane_failure_visibility
    _, errors = _receipt_section_value("Lane failures", print_lane_failure_visibility, failures, None)
    for line in errors:
        print(line)
    print("\nRESIDENCY (latest Claude Code session)")
    from ...interface import registered_cli_command_name
    lines, errors = _receipt_section_value(
        "Residency", lambda: residency_lines(registered_cli_command_name('residency_refresh')), failures, [])
    for line in lines + errors:
        print("  " + line)
    if failures:
        print("Receipt incomplete: one or more sections unavailable")
    return 0


def _receipt_scope_inputs(scope, project, failures):
    """Expose failed scope lookups before rendering the available global receipt."""
    values = []
    for label, value in (("Organization", scope), ("Project", project)):
        if isinstance(value, ReceiptSectionUnavailable):
            failures.append(value)
            print(f"{label} scope unavailable: {value.reason} (scope unknown)")
            value = None
        values.append(value)
    return values


def _receipt_section_value(label, reader, failures, fallback):
    """Keep one failed reader from suppressing independent receipt sections."""
    try:
        value = reader()
        if isinstance(value, ReceiptSectionUnavailable):
            failures.append(value)
            return fallback, [f"{label} unavailable: {value.reason} (count unknown)"]
        return value, []
    except Exception as error:
        unavailable = ReceiptSectionUnavailable(error)
        failures.append(unavailable)
        return fallback, [f"{label} unavailable: {unavailable.reason} (count unknown)"]


def _receipt_tail_components(lane_queue, failures, components):
    basis, unpriced, truncated, quarantine = components
    out = []
    unavailable = []
    for label, reader in (
        ("Queue visibility", lambda: lane_queue._queue_receipt_visibility_lines(failures)),
        ("Queue overload", lane_queue.queue_overload_warning_lines),
        ("Basis", basis), ("Unpriced", unpriced),
        ("Truncated", truncated), ("Quarantine", quarantine),
    ):
        lines, errors = _receipt_section_value(label, reader, failures, [])
        out += lines + errors
        if errors and label in ("Basis", "Unpriced", "Truncated", "Quarantine"):
            unavailable.append(label.lower())
    return out, unavailable



def _receipt_axis_rows(api, rem, ext, sub, evm, plan_label, star):
    rows = [("API (batch + realtime)", api, None),
            ("Remote compute (vast.ai)", rem, None)]
    if ext:                                        # only when there IS external spend — keeps the common table clean
        rows.append(("External (MCP · tool · APIs)", ext, None))
    rows += [(plan_label() + star, (sub or None), None),
             ("Plan usage (Claude Code·Codex·ai)", None, evm)]
    return rows


def _receipt_axis_header(t, asof_label, money, plan_label, axis_exclusions):
    """Build the independent dollar and plan-value table columns."""
    api = (t.get("api") or {}).get("month")
    rem = (t.get("remote") or {}).get("month")
    external = t.get("external")
    ext = None if isinstance(external, ReceiptSectionUnavailable) else (external or {}).get("month")   # non-token external (MCP/tool/API) — a 4th REAL-$ component
    sub = t.get("subscription") or 0
    ev = t.get("est_value") or {}
    evm = ev.get("month")
    asof = asof_label(ev)
    cell = lambda x: (money(x) if x is not None else "—")
    LW = 34
    # An ASSUMED plan fee is not an "Actual $" — it's a default nobody confirmed. The tally already carries
    # `subscription_assumed`; this renderer used to DROP it and print $400 as fact under the Actual column (and
    # label it "Max + Pro" even for a single $20 plan). Mark it, footnote it, and taint the TOTAL the same way.
    assumed = bool(t.get("subscription_assumed")) and (sub or 0) > 0
    star = "*" if assumed else ""
    rows = _receipt_axis_rows(api, rem, ext, sub, evm, plan_label, star)
    out = [f"{'':<{LW}}{'Actual $':>12}{'Est value $':>14}    ← two axes, never added"]
    for label, a, e in rows:
        out.append(f"{label:<{LW}}{cell(a):>12}{cell(e):>14}")
    out.append("─" * (LW + 26))
    total = f"{money(_receipt_axis_total(api, rem, sub, ext))}{star}"
    note = axis_exclusions(t, external)
    out.append(f"{'TOTAL':<{LW}}{total:>12}{cell(evm):>14}{note}")
    return out, asof, assumed, sub


def _receipt_axis_total(api, remote, subscription, external):
    return sum(value or 0 for value in (api, remote, subscription, external))


def _receipt_tree_attribution(tree, indent, format_value, project_limit):
    """Render the attributed plan-value tree with its omitted-project counts."""
    parts = []
    parts.append(indent + "Est value $ by org → team → project (plan usage — NOT billed):")
    for org in sorted(tree, key=lambda o: -tree[o]["month"]):
        o = tree[org]
        parts.append(f"  ▸ {(org or '(unclassified)'):<24}{format_value(o['month']):>9}/mo")
        for team in sorted(o["teams"], key=lambda x: -o["teams"][x]["month"]):
            tm = o["teams"][team]
            parts.append(f"      {(team or 'other'):<22}{format_value(tm['month']):>9}")
            for proj, pm in sorted(tm["projects"].items(), key=lambda x: -x[1])[:project_limit]:
                parts.append(f"         {(proj or '(untagged)'):<24}{format_value(pm):>9}")
            if len(tm["projects"]) > project_limit:
                parts.append(f"         {len(tm['projects']) - project_limit} projects omitted")
    return parts

def emit_receipt_cli_failure(error, json_mode, stop_hook_mode):
    """Emit a scrubbed failure in the requested consumer's output shape."""
    import json
    reason = _receipt_error_display(error)
    message = f"Receipt incomplete: unavailable: {reason} (count unknown)"
    if stop_hook_mode:
        print(json.dumps({"systemMessage": message}))
    elif json_mode:
        print(json.dumps({"tally": None, "tree": None, "intent_family_caps": None,
                          "incomplete": True, "unavailable": reason}))
    else:
        print(message)


def _receipt_scoped_global_components(project, api, remote, external, sub, sub_assumed, est_value, global_value, refusal_type):
    # These costs are installation-wide, unlike the directly attributed API ledger. Allocate each
    # window by the same window's measured plan usage; the flat monthly fee uses month usage.
    shares = {}
    for window in api:
        global_usage = (global_value or {}).get(window) or 0
        scoped_usage = (est_value or {}).get(window) or 0
        # An assumed fallback fee is not a known installation charge. Without usage it
        # contributes no scoped share, while configured fees and actual charges still refuse.
        allocatable = _receipt_allocatable_cost(window, sub, sub_assumed, remote, external)
        if allocatable and (global_usage <= 0 or not est_value
                            or global_value.get("stale") or est_value.get("stale")):
            raise refusal_type(f"Cannot allocate global real-dollar costs to {project!r}: "
                             f"missing or stale plan-usage basis for {window}; "
                             f"global={global_value!r}, scoped={est_value!r}")
        shares[window] = scoped_usage / global_usage if global_usage else 0.0
    sub *= shares["month"]
    remote, external = (_receipt_allocate_component(component, shares) for component in (remote, external))
    return remote, external, sub




def _receipt_allocatable_cost(window, sub, sub_assumed, remote, external):
    subscription = (sub or 0) if window == "month" and not sub_assumed else 0
    return subscription + sum((component or {}).get(window) or 0 for component in (remote, external)
                              if not isinstance(component, ReceiptSectionUnavailable))


def _receipt_allocate_component(component, shares):
    if component is None or isinstance(component, ReceiptSectionUnavailable):
        return component
    return {**component, **{window: component.get(window) * shares[window]
                            if component.get(window) is not None else None for window in shares}}


def _record_receipt_ledger_absence(absent):
    """Keep the existing est-records ledger-presence observation within this context."""
    _RECEIPT_LEDGER_ABSENT.set(absent)


def _receipt_ledger_is_absent():
    return _RECEIPT_LEDGER_ABSENT.get()
