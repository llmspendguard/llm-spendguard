"""Recover gap ownership from row evidence; ``spend_events.provider`` is the SSOT.

Invoice references are evidence, not a second ownership axis. Migration changes
only provider metadata and its audit trail, under one snapshotted transaction.
"""
from datetime import datetime
import copy
import sqlite3
from types import MethodType

from ... import pricing
import spendguard.manage.admission.admission_accessors as budget
from .reconcile_estimate_stage import _ledger_read_connection, _iter_reconcile_bulk_chunk_rows, observe_reconcile_read, RECONCILE_BULK_READ_TIME_BUDGET_S
from ...ledger_writer import serialize_ledger_function, current_ledger_writer_connection

RECONCILE_GAP_UNOWNED_VALUES = frozenset((None, "", "?", "unknown", "unattributed", "(reconciled)"))
RECONCILE_GAP_INVOICE_SEPARATOR = ":"
RECONCILE_GAP_PERIOD_FORMAT = "%Y-%m"
RECONCILE_GAP_OWNERSHIP_ACTOR = "reconcile-gap-ownership"
RECONCILE_GAP_UNKNOWN_REASON = "no-row-local-provider-evidence"
RECONCILE_GAP_LOCKED_REASON = "ownership-metadata-locked"
RECONCILE_GAP_STALE_PLAN = "ownership change set changed during snapshot; retry"


def derive_reconcile_gap_row_owner(row):
    """Parse a provider-period invoice or look up the exact existing model catalog.

    No model prefix inference is used: an absent catalog entry remains unknown.
    Conflicting invoice/catalog evidence remains unknown as well.
    """
    invoice = row["invoice_id"] or ""
    owner, separator, period = invoice.partition(RECONCILE_GAP_INVOICE_SEPARATOR)
    invoice_owner = None
    if separator and owner not in RECONCILE_GAP_UNOWNED_VALUES:
        try:
            if datetime.strptime(period, RECONCILE_GAP_PERIOD_FORMAT).strftime(RECONCILE_GAP_PERIOD_FORMAT) == period:
                invoice_owner = owner
        except ValueError:
            pass
    model = row["model"] or ""
    catalog_owner = pricing.PROVIDERS.get(model) or pricing.PROVIDERS.get(pricing.normalize(model))
    if invoice_owner and catalog_owner and invoice_owner != catalog_owner:
        return None
    return invoice_owner or catalog_owner


def migrate_reconcile_gap_provider_ownership(since=None):
    """Backfill all derivable gaps atomically; report every remaining unowned row.

    Streaming scans have no admission cap. Snapshot and audit failures propagate;
    no incomplete migration can be mistaken for a completed ownership decision.
    """
    return apply_reconcile_gap_provider_ownership(budget.resolve__ledger(), since)


def collect_reconcile_gap_ownership_changes(connection, ledger, condition, parameters, result, observation=None):
    """Collect the complete eligible change set and count unresolved rows."""
    # Keep full rows for auditing the eventual update; no evidence is truncated.
    # If the set cannot fit in memory, fail before taking a snapshot or mutating.
    changes = []
    cursor = connection.execute("SELECT * FROM spend_events WHERE " + condition + " ORDER BY day, id", parameters)
    rows = _iter_reconcile_bulk_chunk_rows(cursor) if hasattr(connection, "_ledger_bulk_chunk_live") else cursor
    for row in rows:
        if observation is not None:
            observation["rows"] += 1
        if row["provider"] not in RECONCILE_GAP_UNOWNED_VALUES:
            continue
        owner = derive_reconcile_gap_row_owner(row)
        if owner and not ledger._is_locked(row):
            changes.append((row, owner))
            continue
        reason = RECONCILE_GAP_LOCKED_REASON if owner else RECONCILE_GAP_UNKNOWN_REASON
        result["unowned"] += 1
        result["gaps"][reason] = result["gaps"].get(reason, 0) + 1
    return changes


def apply_reconcile_gap_provider_ownership(source_ledger, since):
    """Plan and snapshot before reserving the time-limited ledger writer."""
    result = {"backfilled": 0, "unowned": 0, "gaps": {}}
    condition = "recon_marker=?"
    parameters = [budget._RECONCILED]
    if since is not None:
        condition += " AND day>=?"
        parameters.append(since)
    with observe_reconcile_read(source_ledger.db_path, "reconcile-ownership") as observation, \
         _ledger_read_connection(source_ledger.db_path, RECONCILE_BULK_READ_TIME_BUDGET_S, bulk_chunked=True) as connection:
        connection.row_factory = sqlite3.Row
        planning_ledger = copy.copy(source_ledger)
        planning_ledger._conn = connection
        changes = collect_reconcile_gap_ownership_changes(connection, planning_ledger, condition, parameters, result, observation)
    if not changes:
        return result
    budget.resolve_snapshot_once(RECONCILE_GAP_OWNERSHIP_ACTOR)
    return commit_reconcile_gap_ownership_plan(source_ledger, condition, parameters, result, changes)


@serialize_ledger_function
def commit_reconcile_gap_ownership_plan(source_ledger, condition, parameters, result, changes):
    """Revalidate and apply a snapshotted ownership plan atomically."""
    with budget.resolve__lock():
        ledger = copy.copy(source_ledger)
        audit_override = source_ledger.__dict__.get("_audit")
        if getattr(audit_override, "__self__", None) is source_ledger:
            ledger._audit = MethodType(audit_override.__func__, ledger)
        connection = current_ledger_writer_connection(ledger.db_path)
        ledger._conn = connection
        connection.execute("BEGIN IMMEDIATE")
        try:
            # The snapshot runs before SQLite acquires its write lock, so a
            # different process can change existing rows or add new eligible
            # rows during that interval. Repeat the complete selection after
            # BEGIN IMMEDIATE: SQLite Row equality covers every selected column,
            # and the paired owner covers changes to derivation or lock status.
            # ORDER BY day, id makes the two complete sets comparable without relying
            # on the query planner's incidental iteration order. A mismatch
            # aborts the entire transaction before its first update or audit.
            current_result = {"unowned": 0, "gaps": {}}
            current_changes = collect_reconcile_gap_ownership_changes(
                connection, ledger, condition, parameters, current_result)
            if current_changes != changes:
                raise RuntimeError(RECONCILE_GAP_STALE_PLAN)
            for row, owner in changes:
                connection.execute("UPDATE spend_events SET provider=?,revision=revision+1 WHERE id=?",
                                   (owner, row["id"]))
                ledger._audit(row["id"], RECONCILE_GAP_OWNERSHIP_ACTOR, RECONCILE_GAP_OWNERSHIP_ACTOR,
                              "provider", row["provider"], owner, "row-local ownership evidence")
                result["backfilled"] += 1
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
    return result
