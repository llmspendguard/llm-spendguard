"""Materialize receipt data for the background refresh owner."""

import datetime as _dt
from functools import cache
import io
import sqlite3
import time
from types import SimpleNamespace

RECEIPT_PARTIAL_MAX_MAINTENANCE_INTERVALS = 3
# Partials under the former key recorded some failed sections as good, so they must not be resumed.
RECEIPT_PARTIAL_KEY = "receipt_render_partial_cells"
RECEIPT_CHECKPOINT_RESERVE_FRACTION = 0.5
RECEIPT_BASE_CELL_NAMES = (
    "est_cells", "org", "tally", "intent_by_day", "intent_family_caps", "basis",
    "queue.depth", "queue.blocked", "queue.overload", "lane_failures", "residency_context", "codex_sessions",
    "diagnostics.plan_label", "diagnostics.lane_activity", "diagnostics.routed_lane_value", "diagnostics.est_by_source",
    "diagnostics.basis_line", "diagnostics.unpriced_lines", "diagnostics.truncated_lines", "diagnostics.quarantine_lines",
    "diagnostics.tail", "diagnostics.savings", "diagnostics.estimate_caption", "diagnostics.intent_family_lines",
    "diagnostics.reliability_health", "stop_line",
)

from ...store import configuration as config
from .receipt_tally import (
    _asof_label, _basis_line, _est_by_source, _est_cells, _lane_activity,
    _plan_label, _quarantine_lines, _receipt_aggregate_cache_path,
    _routed_lane_value, _truncated_lines, _unpriced_lines, _windows, tally,
    receipt_estimate_read_scope, receipt_project_failure_payload,
)


def refresh_receipt_render_snapshot(*, deadline_s=None, maintenance_interval_s=None):
    """Build one complete snapshot within the caller's relative time budget."""
    from ...store.spend_search import LedgerQueryDeadline, LedgerReadTimeout, LedgerReadSchemaError, ledger_query_work_scope
    from ...store.money_ledger import ReceiptRollupNotReady, require_ready_receipt_rollups
    cell_seconds = {}
    progress = {"cells_done": 0, "cells_total": 0}
    try:
        with ledger_query_work_scope(deadline_s=deadline_s) as scope, require_ready_receipt_rollups():
            return _materialize_receipt_snapshot(scope, cell_seconds, progress, maintenance_interval_s)
    except (sqlite3.DatabaseError, LedgerReadSchemaError):
        return {"status": "deferred", "reason": "rollup_generation_unavailable", "cell_seconds": cell_seconds,
                **progress}
    except ReceiptRollupNotReady as error:
        return {"status": "deferred", "reason": "rollup_backfill_incomplete", "detail": str(error),
                "cell_seconds": cell_seconds, **progress}
    except (LedgerQueryDeadline, LedgerReadTimeout):
        return {"status": "deferred", "cell_seconds": cell_seconds, **progress}


def _materialize_receipt_snapshot(scope, cell_seconds, progress, maintenance_interval_s):
    flush = []
    try:
        with receipt_estimate_read_scope():
            return _collect_receipt_snapshot(scope, cell_seconds, progress, maintenance_interval_s, flush)
    finally:
        if flush:
            flush[0]()


def _receipt_cell_outcome(operation):
    """Return a cell value and the distinct reasons any part of it was unavailable."""
    from ...store.money_ledger import ReceiptRollupNotReady
    from ...store.spend_search import LedgerQueryDeadline, LedgerReadTimeout
    from .receipt_section_output import ReceiptSectionUnavailable
    with ReceiptSectionUnavailable.collect_reasons() as reasons:
        try:
            result = operation()
        except (LedgerQueryDeadline, LedgerReadTimeout, ReceiptRollupNotReady):
            raise
        except Exception as error:
            result = receipt_project_failure_payload(error)
    if isinstance(result, ReceiptSectionUnavailable):
        reasons.append(result.reason)
        result = {"error": result.reason}
    return result, list(dict.fromkeys(reasons))


def _describe_failed_receipt_sections(failed_sections):
    """Date each failure and its last good value, using the snapshot about to be replaced."""
    if not failed_sections:
        return []
    from .receipt_snapshot_reader import read_receipt_render_snapshot
    previous = read_receipt_render_snapshot(_receipt_aggregate_cache_path()) or {}
    previous_failed = previous.get("failed_sections")
    if previous_failed is None:
        # A snapshot written before failures were kept by section cannot say which sections were good.
        previous_failed, previous_good_at = {}, None if previous.get("failures") else previous.get("as_of")
    else:
        previous_good_at = previous.get("as_of")
    lines = []
    for label, failure in failed_sections.items():
        failure["last_good_at"] = (previous_failed[label].get("last_good_at") if label in previous_failed
                                   else previous_good_at)
        lines.append(f"{label}: {failure['reason']} (failed at {failure['failed_at']}; "
                     f"last good {failure['last_good_at'] or 'not recorded'})")
    return lines


def _collect_receipt_snapshot(scope, cell_seconds, progress, maintenance_interval_s, flush):
    """Collect receipt projections under one interruptible ledger budget.

    Cells stop at the budget minus the reserve; the save that follows them may use the reserve.
    """
    save_deadline_at = scope.deadline_at
    scope.deadline_at = save_deadline_at - scope.deadline_s * RECEIPT_CHECKPOINT_RESERVE_FRACTION
    from ...store.spend_search import LedgerQueryDeadline
    from ...store.money_ledger import ReceiptRollupNotReady
    from ...manage.admission import (intent_family_budget_lines, intent_family_budget_statuses,
                                     receipt_snapshot_basis, receipt_snapshot_closed_days_ready,
                                     receipt_snapshot_intent_days)
    from ...manage import token_operations as lane_queue
    from ...analyze.measurement import launchd_receipt_health
    from .receipt_render import _conv_org, _saved_lines, render_line
    from .receipt_section_output import _receipt_tail_components
    from ...generate.spend_capture import receipt_codex_session_snapshots, receipt_residency_snapshot
    from ...interface import registered_cli_command_name
    from ...store.spend_search import print_lane_failure_visibility

    from ...store.money_ledger import (current_ledger_writer_connection, read_closed_day_change_counter,
                                      run_ledger_write)
    from ...store.spend_search import resolve__ledger_read_connection

    def receipt_snapshot_generation():
        with resolve__ledger_read_connection(path=config.db_path()) as connection:
            counter = read_closed_day_change_counter(connection)
        return [_dt.datetime.now(_dt.timezone.utc).date().isoformat(), counter]

    partial_path = _receipt_aggregate_cache_path().with_name(
        _receipt_aggregate_cache_path().name + ".partial")
    current_generation = receipt_snapshot_generation()
    now = _dt.datetime.now(_dt.timezone.utc)
    if maintenance_interval_s is None:
        maintenance_interval_s = config.advisor_num(
            "receipt_refresh_interval_seconds", lane_queue.RECEIPT_REFRESH_INTERVAL_SECONDS_DEFAULT)
    max_age = _dt.timedelta(seconds=maintenance_interval_s * RECEIPT_PARTIAL_MAX_MAINTENANCE_INTERVALS)
    partial = config.read_json_cache_entry(partial_path, RECEIPT_PARTIAL_KEY)
    try:
        created_at = _dt.datetime.fromisoformat(partial["created_at"])
        cells = partial["cells"]
        if not isinstance(cells, dict):
            raise ValueError("invalid receipt partial cells")
        cell_times = [_dt.datetime.fromisoformat(cell["computed_at"]) for cell in cells.values()]
        last_progress = max(cell_times + [_dt.datetime.fromisoformat(partial.get("slice_progress_at", partial["created_at"]))], default=created_at)
        valid = (partial and partial["generation"] == current_generation
                 and now - last_progress <= max_age
                 and now >= last_progress >= created_at
                 and all(isinstance(cell, dict) and "value" in cell and "computed_at" in cell
                         and isinstance(cell.get("failures", []), list)
                         and _dt.datetime.fromisoformat(cell["computed_at"]).tzinfo is not None
                         for cell in partial["cells"].values()))
    except (KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        partial = {"generation": current_generation, "created_at": now.isoformat(), "cells": {}}
    cached_cells = partial["cells"]
    partial.pop("project_tally_slices", None)
    for label in tuple(cached_cells):
        if label not in RECEIPT_BASE_CELL_NAMES or cached_cells[label].get("failures"):
            del cached_cells[label]
    dirty_partial = False
    failed_sections = {}
    progress["cells_done"] = len(cached_cells)
    progress["cells_total"] = max(len(cached_cells), len(RECEIPT_BASE_CELL_NAMES))

    def persist_partial():
        config.update_json(partial_path, lambda _data: {RECEIPT_PARTIAL_KEY: partial},
                           reason="receipt render partial", keep_backups=0, required=True, durable=True,
                           replace_existing=True, first_line_key=RECEIPT_PARTIAL_KEY)

    def flush_partial():
        if dirty_partial:
            persist_partial()

    flush.append(flush_partial)

    def capture(label, operation, sources=()):
        """Compute or resume one cell; a cell built from a failed source is not reusable either."""
        nonlocal dirty_partial
        started = time.monotonic()
        try:
            if label in cached_cells:
                return cached_cells[label]["value"]
            if time.monotonic() >= scope.deadline_at:
                raise LedgerQueryDeadline(scope.deadline_s)
            result, reasons = _receipt_cell_outcome(operation)
            if reasons and time.monotonic() >= scope.deadline_at:
                # The section ran out of time: it is unfinished work for the next tick, not a failed section.
                raise LedgerQueryDeadline(scope.deadline_s)
            computed_at = _dt.datetime.now(_dt.timezone.utc).isoformat()
            if reasons:
                failed_sections[label] = {"reason": "; ".join(reasons), "failed_at": computed_at}
            cached_cells[label] = {"value": result, "computed_at": computed_at, "failures": reasons + [
                f"{source} failed" for source in sources if cached_cells[source]["failures"]]}
            dirty_partial = True
            progress["cells_done"] = len(cached_cells)
            return result
        finally:
            cell_seconds[label] = time.monotonic() - started

    ready = receipt_snapshot_closed_days_ready()
    if ready is not True:
        return {"status": "deferred", "reason": "rollup_backfill_incomplete", "cell_seconds": cell_seconds,
                **progress}
    cells = capture("est_cells", _est_cells)
    progress["cells_total"] = len(RECEIPT_BASE_CELL_NAMES)
    def diagnostics_for_tally(value, label):
        available = isinstance(value, dict) and "error" not in value
        return {"savings": capture(f"{label}.savings", lambda: _saved_lines(value) if available
                                   else {"error": "tally unavailable"}, sources=("tally",)),
                "estimate_caption": capture(f"{label}.estimate_caption", lambda: _asof_label(value.get("est_value") or {})
                                             if available else {"error": "tally unavailable"}, sources=("tally",))}

    def lane_failure_lines():
        output = io.StringIO()
        print_lane_failure_visibility(output=output)
        return output.getvalue().splitlines()

    basis = capture("basis", lambda: receipt_snapshot_basis(_windows()[2]))
    basis_reader = cache(lambda: _basis_line(basis) if isinstance(basis, dict) and "error" not in basis
                         else _basis_line())
    unpriced_reader, truncated_reader, quarantine_reader = map(cache, (_unpriced_lines, _truncated_lines,
                                                                       _quarantine_lines))

    snapshot = {
        "as_of": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "org": capture("org", _conv_org),
        "tally": capture("tally", tally),
        "est_cells": cells,
        "intent_by_day": capture("intent_by_day", receipt_snapshot_intent_days),
        "intent_family_caps": capture("intent_family_caps", intent_family_budget_statuses),
        "basis": basis,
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
            "basis_lines": capture("diagnostics.basis_line", basis_reader),
            "unpriced": capture("diagnostics.unpriced_lines", unpriced_reader),
            "truncated": capture("diagnostics.truncated_lines", truncated_reader),
            "quarantine": capture("diagnostics.quarantine_lines", quarantine_reader),
        },
    }
    residency_context = snapshot["residency_context"]
    snapshot["residency"] = residency_context.get("lines") if isinstance(residency_context, dict) else None
    queue_display = SimpleNamespace(
        _queue_receipt_visibility_lines=lane_queue.queue_receipt_visibility_lines,
        queue_overload_warning_lines=lane_queue.queue_overload_warning_lines)
    tail = capture("diagnostics.tail", lambda: _receipt_tail_components(
        queue_display, [], (basis_reader, unpriced_reader, truncated_reader, quarantine_reader)),
        sources=("diagnostics.basis_line", "diagnostics.unpriced_lines", "diagnostics.truncated_lines",
                 "diagnostics.quarantine_lines"))
    snapshot["diagnostics"].update(diagnostics_for_tally(snapshot["tally"], "diagnostics"))
    snapshot["diagnostics"].update({
        "tail": tail[0] if isinstance(tail, (tuple, list)) else tail,
        "exclusions": tail[1] if isinstance(tail, (tuple, list)) else tail,
        "intent_family_lines": capture("diagnostics.intent_family_lines", intent_family_budget_lines),
        "reliability_health": capture("diagnostics.reliability_health", launchd_receipt_health),
    })
    health = snapshot["diagnostics"]["reliability_health"]
    tally_value = snapshot["tally"]
    snapshot["stop_line"] = capture("stop_line", lambda: (
        f"Spend tally unavailable: {tally_value['error']}"
        if isinstance(tally_value, dict) and tally_value.get("error")
        else render_line(tally_value, reliability_health=health if isinstance(health, str) else "")),
        sources=("tally", "diagnostics.reliability_health"))
    scope.deadline_at = save_deadline_at
    snapshot["cell_seconds"] = cell_seconds
    snapshot["failures"] = _describe_failed_receipt_sections(failed_sections)
    snapshot["failed_sections"] = failed_sections
    snapshot["as_of"] = min(cell["computed_at"] for cell in cached_cells.values())
    if receipt_snapshot_generation() != current_generation:
        dirty_partial = False
        partial_path.unlink(missing_ok=True)
        return {"status": "deferred", "reason": "generation_changed", "cell_seconds": cell_seconds,
                **progress}
    generation_changed_at_publication = False
    def require_receipt_publication_budget():
        nonlocal generation_changed_at_publication, dirty_partial
        if time.monotonic() >= scope.deadline_at:
            raise LedgerQueryDeadline(scope.deadline_s)
        counter = read_closed_day_change_counter(current_ledger_writer_connection(config.db_path()))
        generation_at_replace = [_dt.datetime.now(_dt.timezone.utc).date().isoformat(), counter]
        if generation_at_replace != current_generation:
            generation_changed_at_publication = True
            dirty_partial = False
            partial_path.unlink(missing_ok=True)
            raise ReceiptRollupNotReady()

    def publish_receipt_under_writer_lease():
        config.update_json(_receipt_aggregate_cache_path(),
                           lambda data: data.update({"render_snapshot": snapshot}),
                           reason="receipt render snapshot", first_line_key="render_snapshot",
                           required=True, durable=True, before_replace=require_receipt_publication_budget)

    try:
        run_ledger_write(publish_receipt_under_writer_lease, config.db_path(), deadline_at=scope.deadline_at)
    except ReceiptRollupNotReady:
        if not generation_changed_at_publication:
            raise
        return {"status": "deferred", "reason": "generation_changed", "cell_seconds": cell_seconds, **progress}
    dirty_partial = False
    partial_path.unlink(missing_ok=True)
    return snapshot
