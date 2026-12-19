"""Read health records with optional side-effect-free semantics."""

def _health_red_is_superseded(resource, kind, source, row_ts, read_only, reliability, platform_accessors):
    import datetime

    try:
        if source == "event" and kind == "lane":
            return "recovered" if not reliability._execution_accessors.resolve__lane_cooling(resource) else None
        if source == "sweep" and kind == "metered":
            return "stale" if reliability._metered_target(resource) is None else None
        if source == "sweep" and kind == "lane":
            ok, timestamp = (platform_accessors.resolve__last_probe_ok(resource, strict=True) if read_only else
                             platform_accessors.resolve__last_probe_ok(resource))
            if timestamp and ok and datetime.datetime.fromisoformat(timestamp.replace("Z", "+00:00")) > \
                    datetime.datetime.fromisoformat(row_ts.replace("Z", "+00:00")):
                return "stale_lanes"
    except Exception:
        if read_only:
            raise
    return None


def _route_health_reds_impl(reliability, platform_accessors, since_hours=48, *, read_only=False):
    import datetime
    from spendguard.manage import admission as budget

    cutoff = ((datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=since_hours)).isoformat(timespec="seconds")
              if since_hours is not None else "")
    try:
        rows = _read_health_red_rows(cutoff, read_only, budget, reliability)
        out = []
        superseded = {"recovered": [], "stale": [], "stale_lanes": []}
        for resource, kind, reason, fix, command, source, row_ts, failure_kind in rows:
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


def _read_health_red_rows(cutoff, read_only, budget, reliability):
    from contextlib import closing
    from pathlib import Path
    from spendguard.store.configuration import db_path, ledger_op, open_ledger_connection

    query = ("SELECT resource,kind,reason,fix,command,source,ts,failure_kind FROM lane_health "
             "WHERE reachable=0 AND ts>=?")
    if read_only:
        path = Path(db_path()).resolve()
        if not path.exists():
            return []
        with closing(open_ledger_connection(path.as_uri() + "?mode=ro", uri=True, tune=False)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lane_health'").fetchone():
                return []
            return db.execute(query, (cutoff,)).fetchall()
    reliability._health_db()
    with ledger_op(budget.BUDGET_AUXILIARY_POOL_KEY,
                          budget.resolve__ensure_budget_auxiliary_read_schema) as db, budget.resolve__lock():
        return db.execute(query, (cutoff,)).fetchall()


def _read_stale_healthy_snapshot(stale_hours):
    """Read stale successes from the one-row-per-resource health snapshot."""
    import datetime
    from pathlib import Path
    from spendguard.store.configuration import db_path
    from spendguard.store.spend_search import LedgerSQLReadRequest, ledger_read_table_exists, read_ledger_sql

    path = Path(db_path()).resolve()
    if not path.exists():
        return []
    cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=stale_hours)).isoformat(timespec="seconds")
    if not ledger_read_table_exists("lane_health", path):
        return []
    rows = read_ledger_sql(LedgerSQLReadRequest(
        "SELECT resource,kind,ts FROM lane_health WHERE reachable=1 AND ts<?", (cutoff,)), path)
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
        reason_join = "LEFT JOIN lane_health_unmeasured_reason r ON r.resource=a.resource" if has_reason else ""
        rows = db.execute(f"SELECT a.resource,a.kind,h.reachable,h.ts,{reason_select} FROM lane_health_unmeasured a "
                          f"LEFT JOIN lane_health h ON h.resource=a.resource {reason_join}").fetchall()
    return [{"resource": resource, "kind": kind, "last_reachable": reachable, "ts": ts,
             "unmeasured_attempt": True, "attempt_reason": reason} for resource, kind, reachable, ts, reason in rows]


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
        rows = [db.execute("SELECT reachable,reason,ts FROM lane_health WHERE resource=?", (resource,)).fetchone()
                for resource in resources]
    return {resource: {"reachable": bool(row[0]), "reason": row[1], "ts": row[2]}
            for resource, row in zip(resources, rows) if row}
