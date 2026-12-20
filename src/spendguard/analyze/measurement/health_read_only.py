"""Read health records with optional side-effect-free semantics."""

def _health_red_is_superseded(resource, kind, source, row_ts, read_only, reliability, platform_accessors):
    import datetime

    try:
        if source == "event" and kind == "lane" and not read_only:
            return "recovered" if not reliability._execution_accessors.resolve__lane_cooling(resource) else None
        if source == "sweep" and kind == "metered":
            return "stale" if reliability._metered_target(resource) is None else None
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

    cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=since_hours)).isoformat(timespec="seconds")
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

    query = ("SELECT resource,kind,reason,fix,command,source,ts,failure_kind FROM lane_health "
             "WHERE reachable=0 AND ts>=?")
    if include_success:
        if not read_only or resources is None:
            raise ValueError("health events require a bounded read-only resource list")
        query = ("SELECT resource,kind,reason,fix,command,source,ts,failure_kind,reachable "
                 "FROM lane_health WHERE 1=1")
    def fetch_requested_health_red_rows(db):
        if include_success:
            return [row for kind, resource in dict.fromkeys(resources)
                    for row in db.execute(query + " AND resource=? AND kind=? LIMIT 1",
                                          (resource, kind)).fetchall()]
        if resources is None:
            return db.execute(query, (cutoff,)).fetchall()
        return [row for kind, resource in dict.fromkeys(resources)
                for row in db.execute(query + " AND resource=? AND kind=? LIMIT 1",
                                      (cutoff, resource, kind)).fetchall()]

    if read_only:
        path = Path(db_path()).resolve()
        if include_success:
            try:
                path.stat()
            except FileNotFoundError:
                return []
        with closing(open_ledger_connection(path.as_uri() + "?mode=ro", uri=True, tune=False)) as db:
            if include_success and not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='lane_health'"
            ).fetchone():
                return []
            return fetch_requested_health_red_rows(db)
    reliability._health_db()
    with ledger_op(budget.BUDGET_AUXILIARY_POOL_KEY,
                          budget.resolve__ensure_budget_auxiliary_read_schema) as db, budget.resolve__lock():
        return fetch_requested_health_red_rows(db)
