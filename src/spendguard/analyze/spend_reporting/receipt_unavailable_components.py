"""Receipt failure display helpers."""

def _receipt_current_caption_value(reader, label="Plan usage caption"):
    """Report a caption failure to the active collector when one exists."""
    from .receipt_section_output import _RECEIPT_SECTION_FAILURES, _receipt_section_value
    failures = _RECEIPT_SECTION_FAILURES.get()
    if failures is None:
        failures = []
    return _receipt_section_value(label, reader, failures, "")


def _receipt_input_cache_failure_suffix(cache):
    from .receipt_section_output import ReceiptSectionUnavailable
    if isinstance(cache, ReceiptSectionUnavailable):
        return f"  ::  input cache unavailable: {cache.reason}"
    return ""


def _receipt_component_unavailable_suffix(t):
    from .receipt_section_output import ReceiptSectionUnavailable
    failures = [f"{name} (unavailable: {value.reason})" for name in ("remote", "external")
                if isinstance((value := t.get(name)), ReceiptSectionUnavailable)]
    if "API (unavailable)" in (t.get("real_month_excludes") or []):
        failures.insert(0, "API (unavailable)")
    return " · excludes: " + ", ".join(failures) if failures else ""


def _receipt_axis_exclusions(t, external):
    from .receipt_section_output import ReceiptSectionUnavailable
    exclusions = list(t.get("receipt_exclusions") or [])
    if "API (unavailable)" in (t.get("real_month_excludes") or []):
        exclusions.append("API")
    if isinstance(t.get("remote"), ReceiptSectionUnavailable):
        exclusions.append("remote")
    if isinstance(external, ReceiptSectionUnavailable):
        exclusions.append("external")
    return " · excludes: " + ", ".join(f"{name} (unavailable)" for name in exclusions) if exclusions else ""


def _receipt_component_unavailable_lines(t, failures):
    from .receipt_section_output import ReceiptSectionUnavailable
    lines = []
    for name, key in (("remote", "remote"), ("external", "external"), ("est value", "est_value")):
        value = t.get(key)
        if isinstance(value, ReceiptSectionUnavailable):
            failures.append(value)
            lines.append(f"{name.title()} unavailable: {value.reason} (amount unknown)")
    return lines


def _receipt_current_component_lines(t):
    from .receipt_section_output import _RECEIPT_SECTION_FAILURES
    failures = _RECEIPT_SECTION_FAILURES.get()
    return _receipt_component_unavailable_lines(t, failures if failures is not None else [])


def _receipt_estimate_line_suffix(value, formatter):
    from .receipt_section_output import ReceiptSectionUnavailable
    if isinstance(value, ReceiptSectionUnavailable):
        return f"  ::  est value unavailable: {value.reason}"
    return f"  ::  est value {formatter(value.get('month'))}/mo" if value else ""


def _receipt_estimate_is_available(value):
    from .receipt_section_output import ReceiptSectionUnavailable
    return bool(value) and not isinstance(value, ReceiptSectionUnavailable)


def _receipt_project_est_breakdown(repo, read_cells):
    from .receipt_section_output import ReceiptSectionUnavailable
    cells = read_cells()
    if isinstance(cells, ReceiptSectionUnavailable):
        raise OSError(cells.reason)
    rl = (repo or "").strip().lower()
    bd = {}
    for c in cells:
        if rl and c.get("team") != rl and c.get("project") != rl:
            continue
        p = c.get("project") or ""
        bd.setdefault(p, {"month": 0.0})["month"] += c.get("month", 0) or 0
    return bd
