"""Discover receipt scopes from existing project and attribution data."""

import json
import os
import pathlib

from .receipt_section_output import ReceiptSectionUnavailable


def _receipt_discover_cwd_project(cwd, config):
    """Derive the project (repo) tag for a cwd the SAME way the gate tags charges: repo-local .spendguard.json
    `project` → git-root basename → cwd basename. So the scoped tally matches what the ledger recorded."""
    if not cwd:
        return None
    try:
        p = pathlib.Path(cwd) / ".spendguard.json"
        if p.exists():
            proj = (json.loads(p.read_text()).get("project") or "").strip().lower()
            if proj:
                return proj                       # the repo's own configured project name wins
    except Exception as error:
        return ReceiptSectionUnavailable(error)
    return config.git_root_project(cwd) or (os.path.basename(str(cwd).rstrip("/")) or "").lower() or None


def _receipt_discover_conversation_repos(conv, cwd, _project_for_cwd, admission_accessors):
    """The repo(s) THIS conversation is relevant to (collapsed view): the cwd repo + any the conversation touched."""
    repos = set()
    try:
        budget = admission_accessors()
        repos |= set(budget.resolve_projects_for_conv(conv or budget.resolve__conv()))
        cp = _project_for_cwd(cwd) if cwd else (budget.resolve__project() or None)
        if isinstance(cp, ReceiptSectionUnavailable):
            return cp
        if cp:
            repos.add(cp)
    except Exception as error:
        return ReceiptSectionUnavailable(error)
    return sorted(r for r in repos if r)


def _receipt_discover_all_repos(_receipt_est_records, admission_accessors):
    """Every repo with billed charges OR plan-value (expanded view)."""
    records = _receipt_est_records()
    if isinstance(records, ReceiptSectionUnavailable):
        return records
    repos = set()
    try:
        budget = admission_accessors()
        repos |= set(budget.resolve_all_projects())
    except Exception as error:
        return ReceiptSectionUnavailable(error)
    try:
        for srec in records.values():
            # stamp_est_value writes "cells" (keyed org|team|project), NEVER a "repos" key — so the old
            # srec.get("repos") was always empty and every repo tracked ONLY via plan value silently vanished from
            # the --all rollups. A repo is a cell's TEAM or PROJECT (same axis convention as _est_tally(repo=)).
            for cell in (srec.get("cells") or {}).values():
                for _axis in ("team", "project"):
                    _v = (cell.get(_axis) or "").strip().lower()
                    if _v:
                        repos.add(_v)
    except Exception as error:
        return ReceiptSectionUnavailable(error)
    return sorted(r for r in repos if r)


def _receipt_scope_unavailable_line(value):
    """Report a failed scope lookup through the active incomplete collector."""
    if not isinstance(value, ReceiptSectionUnavailable):
        return ""
    from .receipt_section_output import _RECEIPT_SECTION_FAILURES
    failures = _RECEIPT_SECTION_FAILURES.get()
    if failures is not None:
        failures.append(value)
    return f"Receipt scope unavailable: {value.reason} (count unknown)"
