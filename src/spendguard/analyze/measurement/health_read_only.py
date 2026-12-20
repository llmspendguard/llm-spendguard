"""Read health records with optional side-effect-free semantics."""


def _health_snapshot_overlay(db, table):
    """Prefer kind-qualified writes while retaining legacy rows of the same table."""
    qualified = table + "_v2"
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (qualified,)).fetchone():
        return table
    columns = "resource,kind,reachable,reason,fix,command,ts,source,notified_ts,failure_kind"
    return (f"(SELECT {','.join('old.' + column for column in columns.split(','))} FROM {table} old WHERE NOT EXISTS "
            f"(SELECT 1 FROM {qualified} new WHERE new.kind=old.kind AND new.resource=old.resource) "
            f"UNION ALL SELECT {columns} FROM {qualified})")

def _health_red_is_superseded(resource, kind, source, row_ts, read_only, reliability, platform_accessors):
    import datetime

    try:
        if source == "event" and kind == "lane" and not read_only:
            return "recovered" if not reliability._execution_accessors.resolve__lane_cooling(resource) else None
        if source in ("sweep", "event") and kind == "lane":
            ok, timestamp = (platform_accessors.resolve__last_probe_ok(resource, strict=True) if read_only else
                             platform_accessors.resolve__last_probe_ok(resource))
            if timestamp and ok is True and datetime.datetime.fromisoformat(timestamp.replace("Z", "+00:00")) > \
                    datetime.datetime.fromisoformat(row_ts.replace("Z", "+00:00")):
                return "stale_lanes"
    except Exception:
        if read_only:
            raise
    return None


def _route_health_reds_impl(reliability, platform_accessors, since_hours, *, read_only=False, resources=None, include_success=False):
    import datetime
    from spendguard.manage import admission as budget

    cutoff = ((datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=since_hours)).isoformat(timespec="seconds")
              if since_hours is not None else "")
    try:
        rows = _read_health_red_rows(cutoff, read_only, budget, reliability, resources, include_success)
        out = []
        superseded = {"recovered": [], "stale": [], "stale_lanes": []}
        for resource, kind, reason, fix, command, source, row_ts, failure_kind, *reachability in rows:
            if include_success:
                out.append({"resource": resource, "kind": kind, "reason": reason, "ts": row_ts,
                            "reachable": reachability[0]})
                continue
            bucket = _health_red_is_superseded(resource, kind, source, row_ts, read_only, reliability, platform_accessors)
            if bucket:
                superseded[bucket].append(resource)
            else:
                out.append({"resource": resource, "kind": kind, "reason": reason, "fix": fix,
                            "command": command, "failure_kind": failure_kind, "ts": row_ts})
        if not read_only:
            reliability._prune_superseded_lane_health(superseded["recovered"], superseded["stale"],
                                                       superseded["stale_lanes"])
        return out
    except Exception:
        if read_only:
            raise
        return []


def _read_health_red_rows(cutoff, read_only, budget, reliability, resources=None, include_success=False):
    from contextlib import closing
    from pathlib import Path
    from spendguard.store.configuration import db_path, ledger_op, open_ledger_connection

    if include_success and (not read_only or resources is None):
        raise ValueError("health events require a bounded read-only resource list")

    def fetch_requested_health_red_rows(db):
        snapshot = _health_snapshot_overlay(db, "lane_health")
        columns = "resource,kind,reason,fix,command,source,ts,failure_kind"
        if include_success:
            query = f"SELECT {columns},reachable FROM {snapshot} WHERE resource=? AND kind=? LIMIT 1"
            return [row for kind, resource in dict.fromkeys(resources)
                    for row in db.execute(query, (resource, kind)).fetchall()]
        query = f"SELECT {columns} FROM {snapshot} WHERE reachable=0 AND ts>=?"
        if resources is None:
            return db.execute(query, (cutoff,)).fetchall()
        return [row for kind, resource in dict.fromkeys(resources)
                for row in db.execute(query + " AND resource=? AND kind=? LIMIT 1",
                                      (cutoff, resource, kind)).fetchall()]

    if read_only:
        path = Path(db_path()).resolve()
        try:
            path.stat()
        except FileNotFoundError:
            return []
        with closing(open_ledger_connection(path.as_uri() + "?mode=ro", uri=True, tune=False)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lane_health'").fetchone():
                return []
            return fetch_requested_health_red_rows(db)
    reliability._health_db()
    with ledger_op(budget.BUDGET_AUXILIARY_POOL_KEY,
                   budget.resolve__ensure_budget_auxiliary_read_schema) as db, budget.resolve__lock():
        return fetch_requested_health_red_rows(db)


def _read_stale_healthy_snapshot(stale_hours):
    """Read stale successes from the one-row-per-resource health snapshot."""
    import datetime
    from contextlib import closing
    from pathlib import Path
    from spendguard.store.configuration import db_path, open_ledger_connection
    from spendguard.store.spend_search import LedgerSQLReadRequest, ledger_read_table_exists, read_ledger_sql

    path = Path(db_path()).resolve()
    if not path.exists():
        return []
    cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=stale_hours)).isoformat(timespec="seconds")
    if not ledger_read_table_exists("lane_health", path):
        return []
    with closing(open_ledger_connection(path.as_uri() + "?mode=ro", uri=True, tune=False)) as db:
        snapshot = _health_snapshot_overlay(db, "lane_health")
    rows = read_ledger_sql(LedgerSQLReadRequest(
        f"SELECT resource,kind,ts FROM {snapshot} WHERE reachable=1 AND ts<?", (cutoff,)), path)
    return [{"resource": row["resource"], "kind": row["kind"], "ts": row["ts"], "healthy_snapshot": True}
            for row in rows]


def _read_unmeasured_health_attempts():
    """Read unmeasured attempts alongside, but never instead of, real measurements."""
    from contextlib import closing
    from pathlib import Path
    from spendguard.store.configuration import db_path, open_ledger_connection

    path = Path(db_path()).resolve()
    if not path.exists():
        return []
    with closing(open_ledger_connection(path.as_uri() + "?mode=ro", uri=True, tune=False)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lane_health_unmeasured'").fetchone():
            return []
        has_reason = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lane_health_unmeasured_reason'").fetchone()
        reason_select = "r.reason" if has_reason else "NULL"
        reason_columns = {row[1] for row in db.execute("PRAGMA table_info(lane_health_unmeasured_reason)")} if has_reason else set()
        # Old reason rows were written alongside the name-keyed attempt, whose kind identifies them.
        reason_kind = " AND r.kind=a.kind" if "kind" in reason_columns else ""
        reason_join = f"LEFT JOIN lane_health_unmeasured_reason r ON r.resource=a.resource{reason_kind}" if has_reason else ""
        qualified = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lane_health_unmeasured_v2'").fetchone()
        if qualified:
            attempts = (f"SELECT a.resource,a.kind,a.ts,{reason_select} AS reason FROM lane_health_unmeasured a {reason_join} "
                        "WHERE NOT EXISTS (SELECT 1 FROM lane_health_unmeasured_v2 n "
                        "WHERE n.resource=a.resource AND n.kind=a.kind) UNION ALL "
                        "SELECT a.resource,a.kind,a.ts,r.reason FROM lane_health_unmeasured_v2 a "
                        "LEFT JOIN lane_health_unmeasured_reason_v2 r ON r.resource=a.resource AND r.kind=a.kind")
        else:
            attempts = f"SELECT a.resource,a.kind,a.ts,{reason_select} AS reason FROM lane_health_unmeasured a {reason_join}"
        snapshot = _health_snapshot_overlay(db, "lane_health")
        has_latest = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lane_health_latest_attempt_reason'").fetchone()
        latest_join = ("LEFT JOIN lane_health_latest_attempt_reason l ON l.resource=a.resource AND l.kind=a.kind"
                       if has_latest else "")
        latest_reason = "COALESCE(l.reason,a.reason)" if has_latest else "a.reason"
        rows = db.execute(f"SELECT a.resource,a.kind,h.reachable,h.ts,a.reason,{latest_reason},a.ts FROM ({attempts}) a "
                          f"LEFT JOIN {snapshot} h ON h.resource=a.resource AND h.kind=a.kind {latest_join}").fetchall()
    return [{"resource": resource, "kind": kind, "last_reachable": reachable, "ts": ts,
             "unmeasured_attempt": True, "conservative_reason": conservative_reason,
             "attempt_reason": reason or "overall deadline exceeded", "attempt_ts": attempt_ts}
            for resource, kind, reachable, ts, conservative_reason, reason, attempt_ts in rows]


def _read_deadline_prior_measurements(resources):
    """Read actual measurements for this sweep's deadline-aborted resources."""
    from contextlib import closing
    from pathlib import Path
    from spendguard.store.configuration import db_path, open_ledger_connection

    path = Path(db_path()).resolve()
    if not resources or not path.exists():
        return {}
    with closing(open_ledger_connection(path.as_uri() + "?mode=ro", uri=True, tune=False)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lane_health'").fetchone():
            return {}
        snapshot = _health_snapshot_overlay(db, "lane_health")
        rows = [db.execute(f"SELECT reachable,reason,ts FROM {snapshot} WHERE kind=? AND resource=? AND reachable IS NOT NULL", key).fetchone()
                for key in resources]
    return {key: {"reachable": bool(row[0]), "reason": row[1], "ts": row[2]}
            for key, row in zip(resources, rows) if row}
