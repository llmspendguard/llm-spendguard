"""Materialize receipt data for the background refresh owner."""

import datetime as _dt
import io
import sqlite3
import time
from types import SimpleNamespace

RECEIPT_PARTIAL_MAX_MAINTENANCE_INTERVALS = 3
RECEIPT_PARTIAL_KEY = "receipt_render_partial"
RECEIPT_DIAGNOSTIC_BATCH_SIZE = 64
RECEIPT_SLICE_INITIAL_SIZE = 512
RECEIPT_SLICE_BUDGET_FRACTION = 0.15
RECEIPT_CHECKPOINT_RESERVE_FRACTION = 0.5
RECEIPT_SLICE_GROWTH_LIMIT = 2
RECEIPT_SLICE_MIN_SIZE = 1
RECEIPT_SLICE_MIN_MEASURED_SECONDS = 0.000001
RECEIPT_BASE_CELL_NAMES = (
    "project", "est_cells", "projects", "org", "tally", "intent_by_day", "intent_family_caps", "basis",
    "queue.depth", "queue.blocked", "queue.overload", "lane_failures", "residency_context", "codex_sessions",
    "diagnostics.plan_label", "diagnostics.lane_activity", "diagnostics.routed_lane_value", "diagnostics.est_by_source",
    "diagnostics.basis_line", "diagnostics.unpriced_lines", "diagnostics.truncated_lines", "diagnostics.quarantine_lines",
    "diagnostics.tail", "diagnostics.savings", "diagnostics.estimate_caption", "diagnostics.intent_family_lines",
    "diagnostics.reliability_health", "stop_line",
)
RECEIPT_PROJECT_CELL_SUFFIXES = ("tally", "savings", "estimate_caption")

from ...store import configuration as config
from .receipt_tally import (
    _asof_label, _basis_line, _est_by_source, _est_cells, _lane_activity,
    _plan_label, _quarantine_lines, _receipt_aggregate_cache_path,
    _routed_lane_value, _truncated_lines, _unpriced_lines, _windows, tally,
    receipt_grouped_project_tallies, receipt_grouped_project_estimates, receipt_project_failure_payload,
)


def refresh_receipt_render_snapshot(*, deadline_s=None, maintenance_interval_s=None):
    """Build one complete snapshot within the caller's relative time budget."""
    from ...store.spend_search import LedgerQueryDeadline, LedgerReadTimeout, LedgerReadSchemaError, ledger_query_work_scope
    from ...store.money_ledger import ReceiptRollupNotReady, require_ready_receipt_rollups
    cell_seconds = {}
    progress = {"cells_done": 0, "cells_total": 0}
    try:
        with ledger_query_work_scope(deadline_s=deadline_s) as scope, require_ready_receipt_rollups():
            # Checkpoint serialization and durable replacement run after interrupted reads.
            scope.deadline_at -= scope.deadline_s * RECEIPT_CHECKPOINT_RESERVE_FRACTION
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
        return _collect_receipt_snapshot(scope, cell_seconds, progress, maintenance_interval_s, flush)
    finally:
        if flush:
            flush[0]()


def _collect_receipt_snapshot(scope, cell_seconds, progress, maintenance_interval_s, flush):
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
    dirty_partial = False
    failures = []
    # The project-specific cells are added after the project inventory is known.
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

    def capture(label, operation):
        nonlocal dirty_partial
        started = time.monotonic()
        operation_finished = False
        try:
            if label in cached_cells:
                cached = cached_cells[label]
                failures.extend(cached.get("failures", []))
                return cached["value"]
            if time.monotonic() >= scope.deadline_at:
                raise LedgerQueryDeadline(scope.deadline_s)
            result = operation()
            operation_finished = True
            cell_failures = []
            if isinstance(result, ReceiptSectionUnavailable):
                failures.append(result.reason)
                cell_failures.append(result.reason)
                result = {"error": result.reason}
            if label.startswith("project_diagnostics.") and isinstance(result, dict):
                failures.extend(result["failures"])
                cell_failures.extend(result["failures"])
            if label == "project_tallies" and isinstance(result, dict):
                project_failures = [value["error"] for value in result.values()
                                    if isinstance(value, dict) and "error" in value]
                failures.extend(project_failures)
                cell_failures.extend(project_failures)
            cached_cells[label] = {"value": result, "computed_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
                                   "failures": cell_failures}
            dirty_partial = True
            progress["cells_done"] = len(cached_cells)
            return result
        except (LedgerQueryDeadline, LedgerReadTimeout, ReceiptRollupNotReady):
            raise
        except Exception as error:
            if operation_finished:
                raise
            if label == "project_tallies":
                raise
            result = receipt_project_failure_payload(error)
            reason = result["error"]
            failures.append(reason)
            cached_cells[label] = {"value": result, "computed_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
                                   "failures": [reason]}
            dirty_partial = True
            progress["cells_done"] = len(cached_cells)
            return result
        finally:
            cell_seconds[label] = time.monotonic() - started

    ready = receipt_snapshot_closed_days_ready()
    if ready is not True:
        return {"status": "deferred", "reason": "rollup_backfill_incomplete", "cell_seconds": cell_seconds,
                **progress}
    project = capture("project", receipt_flow_project)
    cells = capture("est_cells", _est_cells)
    projects = {cell.get("project") for cell in cells} if isinstance(cells, list) else set()
    ledger_projects = capture("projects", receipt_snapshot_projects)
    if isinstance(ledger_projects, list):
        projects.update(ledger_projects)
    if isinstance(project, str):
        projects.add(project)
    progress["cells_total"] = len(RECEIPT_BASE_CELL_NAMES) + 2
    def diagnostics_for_tally(value, label):
        available = isinstance(value, dict) and "error" not in value
        return {"savings": capture(f"{label}.savings", lambda: _saved_lines(value) if available
                                   else {"error": "tally unavailable"}),
                "estimate_caption": capture(f"{label}.estimate_caption", lambda: _asof_label(value.get("est_value") or {})
                                             if available else {"error": "tally unavailable"})}

    def lane_failure_lines():
        output = io.StringIO()
        print_lane_failure_visibility(output=output)
        return output.getvalue().splitlines()

    snapshot = {
        "as_of": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "project": project,
        "org": capture("org", _conv_org),
        "tally": capture("tally", tally),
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
    def collect_tail():
        result = _receipt_tail_components(
            queue_display, tail_failures, (_basis_line, _unpriced_lines, _truncated_lines, _quarantine_lines))
        return {"result": result, "failures": [failure.reason for failure in tail_failures]}
    tail_cell = capture("diagnostics.tail", collect_tail)
    tail = tail_cell.get("result") if isinstance(tail_cell, dict) and "result" in tail_cell else tail_cell
    recorded_tail_failures = tail_cell.get("failures", []) if isinstance(tail_cell, dict) else []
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
        else render_line(tally_value, reliability_health=health if isinstance(health, str) else "")))
    def sliced_project_tallies():
        nonlocal dirty_partial
        from ...manage.admission import (read_receipt_project_spend_slice, read_receipt_project_settlement_slice,
                                        assemble_receipt_project_spend_measures, encode_receipt_settlement_slice,
                                        decode_receipt_settlement_slice)
        names = sorted(name for name in projects if name)
        normalized_names = sorted({name.strip().lower() for name in names})
        today, week, month = _windows()
        windows = {"today": today, "week": week, "month": month}
        state = partial.setdefault("project_tally_slices", {})
        estimates = capture("project_estimates", lambda: receipt_grouped_project_estimates(names))

        def collect_kind(kind, keys, reader):
            nonlocal dirty_partial
            item = state.setdefault(kind, {"cursor": 0, "size": RECEIPT_SLICE_INITIAL_SIZE, "values": {}})
            while item["cursor"] < len(keys):
                if time.monotonic() >= scope.deadline_at:
                    raise LedgerQueryDeadline(scope.deadline_s)
                start = item["cursor"]
                end = min(len(keys), start + item["size"])
                bounds = (keys[start] if start else None, keys[end] if end < len(keys) else None)
                started = time.monotonic()
                try:
                    result = reader(windows, project_bounds=bounds)
                except (sqlite3.OperationalError, LedgerQueryDeadline, LedgerReadTimeout) as error:
                    if isinstance(error, sqlite3.OperationalError) and "interrupted" not in str(error).lower():
                        raise
                    item["size"] = max(RECEIPT_SLICE_MIN_SIZE, item["size"] // RECEIPT_SLICE_GROWTH_LIMIT)
                    dirty_partial = True
                    raise LedgerQueryDeadline(scope.deadline_s) from error
                elapsed = max(time.monotonic() - started, RECEIPT_SLICE_MIN_MEASURED_SECONDS)
                if kind == "settlements":
                    for window, encoded in encode_receipt_settlement_slice(result).items():
                        accumulated = item["values"].setdefault(window, {"values": {}, "disclosure": encoded["disclosure"]})
                        accumulated["values"].update(encoded["values"])
                else:
                    item["values"].update(result)
                item["cursor"] = end
                target = scope.deadline_s * RECEIPT_SLICE_BUDGET_FRACTION
                item["size"] = max(RECEIPT_SLICE_MIN_SIZE, min(item["size"] * RECEIPT_SLICE_GROWTH_LIMIT,
                                  int(item["size"] * target / elapsed)))
                partial["slice_progress_at"] = _dt.datetime.now(_dt.timezone.utc).isoformat()
                dirty_partial = True
            return item["values"]

        rows = collect_kind("spend", normalized_names, read_receipt_project_spend_slice)
        settlements = decode_receipt_settlement_slice(
            collect_kind("settlements", names, read_receipt_project_settlement_slice))
        item = state.setdefault("tallies", {"cursor": 0, "size": RECEIPT_SLICE_INITIAL_SIZE, "values": {}})
        shared_batch = {}
        while item["cursor"] < len(names):
            if time.monotonic() >= scope.deadline_at:
                raise LedgerQueryDeadline(scope.deadline_s)
            start = item["cursor"]
            end = min(len(names), start + item["size"])
            selected = names[start:end]
            started = time.monotonic()
            measures = assemble_receipt_project_spend_measures(selected, windows, rows, settlements)
            values = receipt_grouped_project_tallies(selected, estimates=estimates, measures=measures,
                                                      shared_batch=shared_batch)
            elapsed = max(time.monotonic() - started, RECEIPT_SLICE_MIN_MEASURED_SECONDS)
            item["values"].update(values)
            item["cursor"] = end
            target = scope.deadline_s * RECEIPT_SLICE_BUDGET_FRACTION
            item["size"] = max(RECEIPT_SLICE_MIN_SIZE, min(item["size"] * RECEIPT_SLICE_GROWTH_LIMIT,
                              int(item["size"] * target / elapsed)))
            partial["slice_progress_at"] = _dt.datetime.now(_dt.timezone.utc).isoformat()
            dirty_partial = True
        values = item["values"]
        del partial["project_tally_slices"]
        del cached_cells["project_estimates"]
        return values

    try:
        snapshot["project_tallies"] = capture("project_tallies", sliced_project_tallies)
    except (LedgerQueryDeadline, LedgerReadTimeout, ReceiptRollupNotReady):
        raise
    except Exception as error:
        return {"status": "deferred", "reason": "project_projection_unavailable",
                "detail": ReceiptSectionUnavailable(error).reason, "cell_seconds": cell_seconds, **progress}
    def project_diagnostics(items):
        diagnostics = {}
        diagnostic_failures = []
        def evaluate(operation):
            try:
                value = operation()
                if isinstance(value, ReceiptSectionUnavailable):
                    diagnostic_failures.append(value.reason)
                    return {"error": value.reason}
                return value
            except (LedgerQueryDeadline, LedgerReadTimeout, ReceiptRollupNotReady):
                raise
            except Exception as error:
                result = receipt_project_failure_payload(error)
                diagnostic_failures.append(result["error"])
                return result
        for name, value in items:
            available = isinstance(value, dict) and "error" not in value
            diagnostics[name] = {
                "savings": evaluate(lambda value=value, available=available: _saved_lines(value) if available else {"error": "tally unavailable"}),
                "estimate_caption": evaluate(lambda value=value, available=available: _asof_label(value.get("est_value") or {}) if available
                                             else {"error": "tally unavailable"})}
        return {"values": diagnostics, "failures": diagnostic_failures}
    project_items = sorted(snapshot["project_tallies"].items())
    batch_size = RECEIPT_DIAGNOSTIC_BATCH_SIZE
    batch_count = (len(project_items) + batch_size - 1) // batch_size
    progress["cells_total"] += batch_count - 1
    project_values = {}
    for batch_index in range(batch_count):
        items = project_items[batch_index * batch_size:(batch_index + 1) * batch_size]
        diagnostic_cell = capture(f"project_diagnostics.{batch_index}", lambda items=items: project_diagnostics(items))
        project_values.update(diagnostic_cell.get("values", diagnostic_cell))
    snapshot["project_diagnostics"] = project_values
    cell_seconds["project_diagnostics"] = sum(
        duration for label, duration in cell_seconds.items() if label.startswith("project_diagnostics."))
    snapshot["cell_seconds"] = cell_seconds
    snapshot["failures"] = failures + recorded_tail_failures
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
