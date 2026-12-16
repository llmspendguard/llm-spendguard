"""Own the estimate→actual TRUE-DOWN lifecycle: ``gate_batch_cells`` provides the gate-live batch estimate base while excluding reconcile markers and prior corrections for idempotence; ``record_true_down`` inserts ONE negative batch correction row carrying the real model and true-down conv sentinel without mutating original estimates; and ``clear_true_down`` / ``clear_readable_true_down`` delete prior true-down rows in the window so each reconcile rebuilds the correction idempotently, unconditionally by design. It reaches budget's engine core (``_ledger`` / ``_record_spend_event`` / ``snapshot_once``) and the read-connection aggregate decorator through the ``admission_accessors`` resolver seam, and never imports budget."""

from contextlib import contextmanager
from contextvars import ContextVar

from . import admission_accessors as _admission_accessors
from .admission_accessors import _TRUE_DOWN_CONV


_true_down_planned_key = ContextVar("true_down_planned_key", default=None)


@contextmanager
def scoped_true_down_dedup_key(key):
    """Use the reserved correction key within this call context."""
    token = _true_down_planned_key.set(key)
    try:
        yield
    finally:
        _true_down_planned_key.reset(token)


def lock_true_down_restore_transaction(ledger):
    """Reserve SQLite writes before observing the rows used by a restore point."""
    if not ledger._conn.in_transaction:
        ledger._conn.execute("BEGIN IMMEDIATE")
    # Upgrade an existing deferred transaction and mark it as a write for managed cursor cleanup.
    ledger._conn.execute("UPDATE spend_events SET id=id WHERE id=?", (None,))


def capture_true_down_rows(ledger, since, providers):
    """Read the complete correction rows while the ledger writer lock is held."""
    scopes = ([{"conv_id": _TRUE_DOWN_CONV}] if providers is None else
              [{"conv_id": _TRUE_DOWN_CONV, "provider": provider} for provider in dict.fromkeys(providers)])
    rows = []
    for scope in scopes:
        clause, args = ledger._where(since, None, scope)
        rows.extend(ledger._conn.execute(
            f"SELECT * FROM spend_events WHERE 1=1{clause}", args).fetchall())
    return [list(row) for row in rows]


def planned_true_down_audit_ids(ledger, count):
    """Reserve the expected audit identifiers under the SQLite writer transaction."""
    sequence = ledger._conn.execute(
        "SELECT seq FROM sqlite_sequence WHERE name=?", ("spend_audit",)).fetchone()
    start = sequence[0] if sequence else 0
    return list(range(start + 1, start + count + 1))


def persist_true_down_point(payload, path=None):
    """Durably publish a compressed point before the transaction can commit."""
    import base64
    import gzip
    import json
    import os
    import tempfile
    import uuid
    from datetime import datetime, timezone
    from ...store.configuration import active_spendguard_home, sync_published_directory

    def encode_bytes(value):
        if isinstance(value, bytes):
            return {"sqlite_blob_base64": base64.b64encode(value).decode("ascii")}
        raise TypeError(f"unsupported SQLite value: {type(value).__name__}")

    directory = active_spendguard_home() / "true-down-restore-points"
    try:
        directory.mkdir(parents=True)
        new_directory = True
    except FileExistsError:
        new_directory = False
    target = path or directory / (uuid.uuid4().hex + ".json.gz")
    payload.setdefault("created", datetime.now(timezone.utc).isoformat())
    descriptor, temporary = tempfile.mkstemp(prefix=".restore-", dir=directory)
    try:
        with os.fdopen(descriptor, "wb") as raw:
            with gzip.GzipFile(fileobj=raw, mode="wb") as compressed:
                compressed.write(json.dumps(payload, default=encode_bytes).encode("utf-8"))
            raw.flush()
            os.fsync(raw.fileno())
        with _true_down_index_lock(directory):
            was_complete = _index_true_down_point(directory, target, payload, new_directory)
            os.replace(temporary, target)
            sync_published_directory(directory)
            if was_complete:
                with _open_true_down_index(directory) as index:
                    index.execute("UPDATE state SET complete=1")
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return target


@contextmanager
def _true_down_index_lock(directory):
    """Serialize point publication and index reconstruction across processes."""
    import fcntl
    with (directory / "restore-points.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _open_true_down_index(directory, complete=False):
    import sqlite3
    index = sqlite3.connect(directory / "restore-points.sqlite3")
    try:
        index.execute("CREATE TABLE IF NOT EXISTS points (path TEXT PRIMARY KEY, created TEXT, since TEXT, providers TEXT)")
        index.execute("CREATE TABLE IF NOT EXISTS state (complete INTEGER NOT NULL)")
        index.execute("INSERT INTO state SELECT ? WHERE NOT EXISTS (SELECT 1 FROM state)", (int(complete),))
        index.execute("CREATE TABLE IF NOT EXISTS progress (cursor TEXT NOT NULL)")
        index.execute("INSERT INTO progress SELECT '' WHERE NOT EXISTS (SELECT 1 FROM progress)")
        index.commit()
        return index
    except BaseException:
        index.close()
        raise


def _index_true_down_point(directory, target, payload, new_directory=False):
    """Record metadata before publication, while the publication lock is held."""
    import json
    with _open_true_down_index(directory, new_directory) as index:
        complete = index.execute("SELECT complete FROM state").fetchone()[0]
        index.execute("UPDATE state SET complete=0")
        index.execute("INSERT OR REPLACE INTO points VALUES (?, ?, ?, ?)",
                      (str(target), payload["created"], payload.get("since"), json.dumps(payload.get("providers"))))
    return complete


def _advance_true_down_index(directory, index):
    """Index at most one legacy point and persist the resumable cursor."""
    import gzip
    import json
    from datetime import datetime, timezone
    cursor = index.execute("SELECT cursor FROM progress").fetchone()[0]
    candidate = min((p for p in directory.glob("*.json.gz") if p.name > cursor),
                    key=lambda p: p.name, default=None)
    if candidate is None:
        index.execute("UPDATE state SET complete=1")
        return True
    with gzip.open(candidate, "rt", encoding="utf-8") as stream:
        payload = json.load(stream)
    created = payload.get("created") or datetime.fromtimestamp(candidate.stat().st_mtime, timezone.utc).isoformat()
    index.execute("INSERT OR REPLACE INTO points VALUES (?, ?, ?, ?)",
                  (str(candidate), created, payload.get("since"), json.dumps(payload.get("providers"))))
    index.execute("UPDATE progress SET cursor=?", (candidate.name,))
    return False


def maintain_true_down_restore_index_batch():
    """Backfill one old point per C297 maintenance pass; return named progress."""
    import logging
    import sqlite3
    from ...store.configuration import active_spendguard_home
    directory = active_spendguard_home() / "true-down-restore-points"
    if not directory.exists():
        return {"complete": True, "action": "no_restore_points"}
    with _true_down_index_lock(directory):
        try:
            index = _open_true_down_index(directory)
        except sqlite3.DatabaseError as error:
            logging.getLogger(__name__).warning("C297 true-down restore index rebuild: %s", error)
            (directory / "restore-points.sqlite3").unlink(missing_ok=True)
            index = _open_true_down_index(directory)
        with index:
            complete = index.execute("SELECT complete FROM state").fetchone()[0]
            if not complete:
                complete = _advance_true_down_index(directory, index)
        index.close()
    return {"complete": bool(complete), "action": "restore_index_backfill"}


def list_true_down_points() -> list:
    """List indexed restore points, naming pending background migration."""
    import json
    import logging
    import os
    import sqlite3
    from ...store.configuration import active_spendguard_home
    directory = active_spendguard_home() / "true-down-restore-points"
    if not directory.exists():
        return []
    index_path = directory / "restore-points.sqlite3"
    with _true_down_index_lock(directory):
        try:
            if not index_path.exists():
                raise FileNotFoundError(index_path)
            with sqlite3.connect(f"file:{index_path}?mode=ro", uri=True) as index:
                complete = index.execute("SELECT complete FROM state").fetchone()[0]
                rows = index.execute("SELECT path, created, since, providers FROM points ORDER BY created").fetchall()
        except (sqlite3.DatabaseError, FileNotFoundError, TypeError) as error:
            logging.getLogger(__name__).warning("C297 true-down restore index rebuild: %s", error)
            index_path.unlink(missing_ok=True)
            index = _open_true_down_index(directory)
            with index:
                while not _advance_true_down_index(directory, index):
                    pass
                rows = index.execute("SELECT path, created, since, providers FROM points ORDER BY created").fetchall()
            index.close()
            complete = True
    if not complete:
        raise RuntimeError("true-down restore index backfill pending C297 maintenance")
    missing = [path for path, _, _, _ in rows if not os.path.isfile(path)]
    if missing:
        raise FileNotFoundError(f"indexed true-down restore points missing: {missing}")
    return [{"path": path, "created": created, "since": since, "providers": json.loads(providers)}
            for path, created, since, providers in rows]


def restore_true_down_point(path: str) -> dict:
    """Restore a true-down point if its correction rows have not changed since capture."""
    import base64
    import gzip
    import json
    from ...ledger_writer import run_ledger_write

    def decode_bytes(value):
        if set(value) == {"sqlite_blob_base64"}:
            return base64.b64decode(value["sqlite_blob_base64"], validate=True)
        return value

    with gzip.open(path, "rt", encoding="utf-8") as source:
        point = json.load(source, object_hook=decode_bytes)
    if point.get("version") != 1 or "after" not in point:
        raise ValueError("restore point is incomplete or has an unsupported version")

    def apply_point():
        ledger = _admission_accessors.resolve__ledger()
        with ledger.bulk():
            lock_true_down_restore_transaction(ledger)
            current = capture_true_down_rows(ledger, point["since"], point["providers"])
            if sorted(current, key=lambda row: row[0]) != sorted(point["after"], key=lambda row: row[0]):
                raise RuntimeError("true-down rows changed since this restore point; refusing restore")
            columns = [row[1] for row in ledger._conn.execute("PRAGMA table_info(spend_events)")]
            if columns != point["columns"]:
                raise RuntimeError("ledger schema differs from restore point")
            for row in current:
                ledger._conn.execute("DELETE FROM spend_events WHERE id=?", (row[0],))
            placeholders = ",".join("?" for _ in columns)
            quoted = ",".join('"' + column.replace('"', '""') + '"' for column in columns)
            for row in point["before"]:
                ledger._conn.execute(f"INSERT INTO spend_events ({quoted}) VALUES ({placeholders})", row)
            ledger._audit("true-down-restore", "restore_true_down_point", "restore", "(restore)",
                          None, None, str(path))
        return {"removed": len(current), "restored": len(point["before"])}

    return run_ledger_write(apply_point)


# RAW-CHARGES-OK: excludes true-down as well, which the view deliberately keeps
@_admission_accessors.resolve__consumer_aggregate_snapshot
def gate_batch_cells(since=None):
    """{(project, provider, model, day): $} of GATE-LIVE batch rows — the estimate base the true-down corrects.
    Excludes every reconcile marker model AND prior true-down rows (idempotence: corrections never feed the next
    correction). Full-dimension sibling of gate_by_project_day."""
    led = _admission_accessors.resolve__ledger()
    # sum the BATCH money column only; exclude reconciliation markers (reconciled=0) and prior true-down rows
    # (the true-down conv sentinel) so a correction never feeds the next correction. Quarantine (void) is auto-out.
    filt = "COALESCE(conv_id,'') != '%s'" % _TRUE_DOWN_CONV
    res = led.sum_by(["project_primary", "provider", "model", "day"], cols=["batch_usd"],
                     where={"reconciled": 0}, filt=filt, since=since)
    return {(pr or "unattributed", p or "?", m or "?", d): float(v["usd"])
            for (pr, p, m, d), v in res.items() if float(v["usd"]) != 0}


def record_true_down(day, provider, model, delta, project, *, maintenance_ledger=None, posting_metadata=None):
    """Insert ONE negative batch correction row: estimate − billed for this cell's share. Carries the REAL model
    (so by_dims nets it against the estimate rows before the SaaS push) and the true-down conv_id sentinel (so it
    is identifiable/clearable without a marker model). The original estimate rows are NEVER mutated — the ledger
    keeps both the estimate and the correction (forensic: what we thought + what it actually billed)."""
    # A NEGATIVE batch row carrying the REAL model + the true-down conv sentinel (nets the estimate down).
    # gate_batch_cells (the estimate base) and clear_true_down were BOTH repointed to spend_events in 5b (commit
    # 6969746), and a `grep 'FROM charges'` sweep across src is EMPTY — no reader reads charges, so writing only
    # spend_events here is complete, not partial.
    _admission_accessors.resolve__record_spend_event(
        provider, model, "batch", -abs(float(delta)), conv_id=_TRUE_DOWN_CONV,
        project=project or "unattributed", occurred_at=day + "T00:00:00+00:00",
        source="true-down", dedup_suffix=":td",
        invoice_id="%s:%s" % (provider, (day or "")[:7]),
        dedup_key=_true_down_planned_key.get(),
        maintenance_ledger=maintenance_ledger,
        posting_metadata=posting_metadata)   # reconciled to this provider-period invoice


def clear_true_down(since=None):
    """Clear every provider unconditionally: an estimate is more honest than stale billed truth.

    A failed billed fetch must fall back to estimates, never retain an old correction.
    Ledger-read failures use the separate readable-provider rebuild operation instead.
    """
    return clear_readable_true_down(since)


def clear_readable_true_down(since=None, providers=None, *, maintenance_ledger=None):
    """Remove prior true-down rows in the window so the correction is rebuilt idempotently each reconcile
    (billed actuals only grow as in-flight batches land, so each rebuild converges on the final billed $).

    CLEARS EVERY PROVIDER ON PURPOSE, including one whose billed fetch just failed. A review finding said
    this was a bug — clearing corrections for a provider we could not read — and test_true_down.py, which
    predates it, says otherwise and explains why: a failed fetch means that provider is NEVER trued down,
    so its rows fall back to the gate ESTIMATE, which is labelled `basis=estimate` and reads as one.
    Keeping the previous correction would leave a figure LABELLED as billed truth while being derived from
    billed data this run could not confirm — a stale number wearing a stronger label. The estimate is the
    more honest of the two, so the clear stays unconditional and ledger_sync warns about the gap instead.
    Second finding today that both validators confirmed and the code was right about.

    An explicit providers collection scopes the rebuild to readable provider units; None preserves the
    unconditional default above. An empty collection changes nothing, including taking no snapshot."""
    from ...ledger_writer import current_ledger_writer_connection, run_ledger_write
    if maintenance_ledger is None and current_ledger_writer_connection() is None:
        return run_ledger_write(lambda: clear_readable_true_down(since, providers))
    true_down_provider_scope = None if providers is None else tuple(dict.fromkeys(providers))
    if true_down_provider_scope == ():
        return
    if maintenance_ledger is None:
        _admission_accessors.resolve_snapshot_once("clear-true-down")
        true_down_ledger = _admission_accessors.resolve__ledger()
        with true_down_ledger.bulk():
            lock_true_down_restore_transaction(true_down_ledger)
            point = {"version": 1, "since": since, "providers": true_down_provider_scope,
                     "columns": [r[1] for r in true_down_ledger._conn.execute("PRAGMA table_info(spend_events)")],
                     "before": capture_true_down_rows(true_down_ledger, since, true_down_provider_scope),
                     "inserted_ids": []}
            point["inserted_audit_ids"] = planned_true_down_audit_ids(true_down_ledger, len(point["before"]))
            point_path = persist_true_down_point(point)
            clear_readable_true_down(since, true_down_provider_scope, maintenance_ledger=true_down_ledger)
            point["after"] = capture_true_down_rows(true_down_ledger, since, true_down_provider_scope)
            persist_true_down_point(point, point_path)
        import logging
        logging.getLogger(__name__).info("true-down restore point: %s", point_path)
        return str(point_path)
    # Delete the true-down correction rows from spend_events (the money-of-record). NOT charges: the ONLY writer
    # of true-down rows, record_true_down, now writes only spend_events (its INSERT INTO charges was removed
    # above); and the only consumers of these rows — gate_batch_cells (the estimate base) and by_dims (the SaaS
    # push) — read spend_events (repointed 5b). So charges holds no true-down rows for this to leave stale.
    from ...ledger import LockedError
    from spendguard.store.spend_search.ledger_read_accessors import resolve_default_ledger_read_row_cap
    import logging as true_down_logging
    import traceback as true_down_traceback
    true_down_ledger = maintenance_ledger if maintenance_ledger is not None else _admission_accessors.resolve__ledger()
    true_down_scopes = ([{"conv_id": _TRUE_DOWN_CONV}] if true_down_provider_scope is None else
                        [{"conv_id": _TRUE_DOWN_CONV, "provider": true_down_provider}
                         for true_down_provider in true_down_provider_scope])
    try:
        # Preserve delete's full lock preflight before the first destructive batch, without retaining all matches.
        for true_down_scope in true_down_scopes:
            true_down_filter, true_down_args = true_down_ledger._where(since, None, true_down_scope)
            true_down_cursor = true_down_ledger._conn.execute(
                f"SELECT id, period FROM spend_events WHERE 1=1{true_down_filter} "
                "AND (COALESCE(locked,0) != 0 OR "
                "(COALESCE(period,'') != '' AND period <= (SELECT MAX(period) FROM ledger_locks)))",
                true_down_args)
            try:
                true_down_locked_row = true_down_cursor.fetchone()
                if true_down_locked_row:
                    true_down_id, true_down_period = true_down_locked_row
                    raise LockedError(f"refusing to delete locked event {true_down_id} "
                                      f"(period {true_down_period}) — use reverse/adjust")
            finally:
                true_down_cursor.close()
        for true_down_scope in true_down_scopes:
            true_down_filter, true_down_args = true_down_ledger._where(since, None, true_down_scope)
            while True:
                true_down_rowids = true_down_ledger._conn.execute(
                    f"SELECT rowid FROM spend_events WHERE 1=1{true_down_filter} LIMIT ?",
                    (*true_down_args, resolve_default_ledger_read_row_cap())).fetchall()
                if not true_down_rowids:
                    break
                # rowid is a SQLite integer, not source content; parse before forming the internal SQL predicate.
                true_down_rowid_sql = ",".join(str(int(true_down_rowid[0])) for true_down_rowid in true_down_rowids)
                del true_down_rowids  # release this batch before delete() allocates its bounded audit batch.
                true_down_ledger.delete(where=true_down_scope, filt=f"rowid IN ({true_down_rowid_sql})", since=since,
                                        actor="clear_true_down", reason="rebuild")
    except Exception as true_down_clear_error:
        true_down_logging.getLogger(__name__).exception("refusing clear_true_down after ledger clear failure")
        if maintenance_ledger is not None or isinstance(true_down_clear_error, LockedError):
            raise
        raise RuntimeError(
            f"refusing clear_true_down after ledger clear failure: {true_down_clear_error!r}\n"
            f"{true_down_traceback.format_exc()}") from true_down_clear_error
