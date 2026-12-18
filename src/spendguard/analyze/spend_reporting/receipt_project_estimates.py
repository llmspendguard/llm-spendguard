"""Helpers extracted from the receipt reporting flow."""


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
