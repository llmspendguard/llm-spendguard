"""Materialize receipt data for the background refresh owner."""

import datetime as _dt
import io
import time
from types import SimpleNamespace

from ...store import configuration as config
from .receipt_tally import (
    _asof_label, _basis_line, _est_by_source, _est_cells, _lane_activity,
    _plan_label, _quarantine_lines, _receipt_aggregate_cache_path,
    _routed_lane_value, _truncated_lines, _unpriced_lines, _windows, tally, ReceiptPlanAllocationRefused,
)


def refresh_receipt_render_snapshot(*, deadline_s=None):
    """Build one complete snapshot within the caller's relative time budget."""
    from ...store.spend_search import LedgerQueryDeadline, LedgerReadTimeout, ledger_query_work_scope
    from ...store.money_ledger import ReceiptRollupNotReady, require_ready_receipt_rollups
    cell_seconds = {}
    try:
        with ledger_query_work_scope(deadline_s=deadline_s) as scope, require_ready_receipt_rollups():
            return _materialize_receipt_snapshot(scope, cell_seconds)
    except ReceiptRollupNotReady:
        return {"status": "deferred", "reason": "rollup_backfill_incomplete", "cell_seconds": cell_seconds}
    except (LedgerQueryDeadline, LedgerReadTimeout):
        return {"status": "deferred", "cell_seconds": cell_seconds}


def _materialize_receipt_snapshot(scope, cell_seconds):
    """Collect receipt projections under one interruptible ledger budget."""
    from ...store.spend_search import LedgerQueryDeadline, LedgerReadTimeout
    from ...store.money_ledger import ReceiptRollupNotReady
    from ...manage.admission import (intent_family_budget_lines, intent_family_budget_statuses,
                                     receipt_flow_project, receipt_snapshot_basis, receipt_snapshot_closed_days_ready,
                                     receipt_snapshot_intent_days, receipt_snapshot_projects)
    from ...manage import token_operations as lane_queue
    from ...analyze.measurement import launchd_receipt_health
    from .receipt_render import _conv_org, _saved_lines, render_line
    from .receipt_section_output import ReceiptSectionUnavailable, _receipt_tail_components
    from ...generate.spend_capture import receipt_codex_session_snapshots, receipt_residency_snapshot
    from ...interface import registered_cli_command_name
    from ...store.spend_search import print_lane_failure_visibility

    failures = []

    def capture(label, operation):
        started = time.monotonic()
        try:
            if time.monotonic() >= scope.deadline_at:
                raise LedgerQueryDeadline(scope.deadline_s)
            result = operation()
            if isinstance(result, ReceiptSectionUnavailable):
                failures.append(result.reason)
                return {"error": result.reason}
            return result
        except (LedgerQueryDeadline, LedgerReadTimeout, ReceiptRollupNotReady):
            raise
        except Exception as error:
            refused = isinstance(error, ReceiptPlanAllocationRefused)
            reason = ReceiptSectionUnavailable(ValueError(str(error)) if refused else error).reason
            failures.append(reason)
            return {"error": reason, "refused": refused}
        finally:
            cell_seconds[label] = time.monotonic() - started

    ready = capture("closed_days_ready", receipt_snapshot_closed_days_ready)
    if ready is not True:
        return {"status": "deferred", "reason": "rollup_backfill_incomplete", "cell_seconds": cell_seconds}
    project = capture("project", receipt_flow_project)
    cells = capture("est_cells", _est_cells)
    projects = {cell.get("project") for cell in cells} if isinstance(cells, list) else set()
    ledger_projects = capture("projects", receipt_snapshot_projects)
    if isinstance(ledger_projects, list):
        projects.update(ledger_projects)
    if isinstance(project, str):
        projects.add(project)
    def diagnostics_for_tally(value, label):
        if not isinstance(value, dict) or "error" in value:
            return {"savings": {"error": "tally unavailable"}, "estimate_caption": {"error": "tally unavailable"}}
        return {"savings": capture(f"{label}.savings", lambda: _saved_lines(value)),
                "estimate_caption": capture(f"{label}.estimate_caption", lambda: _asof_label(value.get("est_value") or {}))}

    def lane_failure_lines():
        output = io.StringIO()
        print_lane_failure_visibility(output=output)
        return output.getvalue().splitlines()

    snapshot = {
        "as_of": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "project": project,
        "org": capture("org", _conv_org),
        "tally": capture("tally", tally),
        "project_tallies": {name: capture(f"project_tallies.{name}", lambda name=name: tally(project=name)) for name in projects if name},
        "est_cells": cells,
        "intent_by_day": capture("intent_by_day", receipt_snapshot_intent_days),
        "intent_family_caps": capture("intent_family_caps", intent_family_budget_statuses),
        "basis": capture("basis", lambda: receipt_snapshot_basis(_windows()[2])),
        "queue": {"depth": capture("queue.depth", lane_queue.queue_depth),
                  "blocked": capture("queue.blocked", lane_queue.queue_gate_blocked_summary),
                  "overload": capture("queue.overload", lane_queue.read_overload_skip)},
        "lane_failures": capture("lane_failures", lane_failure_lines),
        "residency_context": capture("residency_context", lambda: receipt_residency_snapshot(
            registered_cli_command_name('residency_refresh'))),
        "codex_sessions": capture("codex_sessions", receipt_codex_session_snapshots),
        "diagnostics": {
            "plan_label": capture("diagnostics.plan_label", _plan_label),
            "lane_activity": capture("diagnostics.lane_activity", _lane_activity),
            "routed_lane_value": capture("diagnostics.routed_lane_value", _routed_lane_value),
            "est_by_source": capture("diagnostics.est_by_source", _est_by_source),
            "basis_lines": capture("diagnostics.basis_line", _basis_line),
            "unpriced": capture("diagnostics.unpriced_lines", _unpriced_lines),
            "truncated": capture("diagnostics.truncated_lines", _truncated_lines),
            "quarantine": capture("diagnostics.quarantine_lines", _quarantine_lines),
        },
    }
    residency_context = snapshot["residency_context"]
    snapshot["residency"] = residency_context.get("lines") if isinstance(residency_context, dict) else None
    queue_display = SimpleNamespace(
        _queue_receipt_visibility_lines=lane_queue.queue_receipt_visibility_lines,
        queue_overload_warning_lines=lane_queue.queue_overload_warning_lines)
    tail_failures = []
    tail = capture("diagnostics.tail", lambda: _receipt_tail_components(
        queue_display, tail_failures, (_basis_line, _unpriced_lines, _truncated_lines, _quarantine_lines)))
    snapshot["diagnostics"].update(diagnostics_for_tally(snapshot["tally"], "diagnostics"))
    snapshot["diagnostics"].update({
        "tail": tail[0] if isinstance(tail, tuple) else tail,
        "exclusions": tail[1] if isinstance(tail, tuple) else tail,
        "intent_family_lines": capture("diagnostics.intent_family_lines", intent_family_budget_lines),
        "reliability_health": capture("diagnostics.reliability_health", launchd_receipt_health),
    })
    health = snapshot["diagnostics"]["reliability_health"]
    tally_value = snapshot["tally"]
    snapshot["stop_line"] = (f"Spend tally unavailable: {tally_value['error']}"
                             if isinstance(tally_value, dict) and tally_value.get("error")
                             else capture("stop_line", lambda: render_line(
                                 tally_value, reliability_health=health if isinstance(health, str) else "")))
    snapshot["project_diagnostics"] = {
        name: diagnostics_for_tally(value, f"project_diagnostics.{name}") for name, value in snapshot["project_tallies"].items()}
    snapshot["cell_seconds"] = cell_seconds
    snapshot["failures"] = failures + [failure.reason for failure in tail_failures]
    def require_receipt_publication_budget():
        if time.monotonic() >= scope.deadline_at:
            raise LedgerQueryDeadline(scope.deadline_s)

    config.update_json(_receipt_aggregate_cache_path(),
                       lambda data: data.update({"render_snapshot": snapshot}),
                       reason="receipt render snapshot", first_line_key="render_snapshot",
                       required=True, durable=True, before_replace=require_receipt_publication_budget)
    return snapshot
