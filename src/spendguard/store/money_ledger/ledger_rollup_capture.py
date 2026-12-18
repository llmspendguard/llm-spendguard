"""Transactional, conservative capture of repository event writes.

REPLACE and other conflict-resolving repository writes are outside this claim.
The journal records old and new day/scope pairs in the writer's transaction.
"""
import sqlite3

ROLLUP_CHANGE_TABLE = "rollup_event_change"
ROLLUP_STATE_TABLE = "rollup_cache_state"
ROLLUP_FRONTIER_TABLE = "rollup_published_frontier"
ROLLUP_PUBLISHER_LEASE_TABLE = "rollup_publisher_lease"
ROLLUP_CAPTURE_TRUST_TABLE = "rollup_capture_trust"
RECEIPT_CHANGE_FRONTIER_TABLE = "receipt_change_frontier"
RECEIPT_EVENT_IDENTITY_TABLE = "receipt_event_identity_change"
RECEIPT_IDENTITY_FRONTIER_TABLE = "receipt_identity_frontier"
ROLLUP_CAPTURE_VERIFICATION_FORMAT = "owned-triggers-v3"
# INSERT and DELETE have one image; UPDATE can move between two pairs. SQLite
# runs these AFTER triggers only for rows actually written, in the same
# transaction as the event. Duplicate attempts ignored by SQLite never reach
# them. No value column appears in a trigger definition, so additive migrations
# and DROP COLUMN operations on measures do not invalidate the triggers.
_CAPTURE_ACTIONS = (("insert", ("NEW",)), ("update", ("OLD", "NEW")), ("delete", ("OLD",)))
_CUTOVER_RETIRED_TRIGGERS = ("rollup_dirty_event_insert", "rollup_dirty_event_update",
                            "rollup_dirty_event_delete", "rollup_capture_stage_insert",
                            "rollup_capture_stage_update")


def advance_closed_day_change_counter(connection):
    """Advance the generation within the caller's rollup write transaction."""
    connection.execute(f"UPDATE {ROLLUP_STATE_TABLE} SET closed_day_change_counter="
                       "closed_day_change_counter+1 WHERE singleton=1")


def _rollup_capture_identifier(value):
    return '"' + value.replace('"', '""') + '"'


def _rollup_capture_trigger_statements():
    statements = {}
    for action, references in _CAPTURE_ACTIONS:
        name = f"rollup_capture_{action}"
        body = " ".join(
            f"INSERT INTO {ROLLUP_CHANGE_TABLE}(day,org,team,project_primary) "
            f"SELECT {ref}.day,{ref}.org,{ref}.team,{ref}.project_primary "
            f"WHERE {ref}.day IS NOT NULL;" for ref in references)
        statements[name] = f"CREATE TRIGGER {name} AFTER {action.upper()} ON spend_events BEGIN {body} END"
    return statements


def _rollup_capture_catalogue(connection):
    return {row[0]: row[1].strip() for row in connection.execute(
        "SELECT name,sql FROM sqlite_schema WHERE type='trigger' AND tbl_name='spend_events'")}


def _rollup_capture_replace_trigger(connection, name, statement):
    """Move an owned trigger off the cutover backup, or repair it on the live table."""
    occupant = connection.execute("SELECT type,tbl_name FROM sqlite_schema WHERE name=?", (name,)).fetchone()
    allowed = (("trigger", "spend_events"), ("trigger", "spend_events_precutover"))
    if occupant and tuple(occupant) not in allowed:
        raise sqlite3.IntegrityError(f"capture trigger name occupied: {name}")
    connection.execute(f"DROP TRIGGER IF EXISTS {_rollup_capture_identifier(name)}")
    connection.execute(statement)


def _rollup_capture_install(connection):
    """Compare the live table with the declarations, never a persisted inventory."""
    # A table rename carries triggers with it. Inspecting sqlite_schema by the
    # live table name is essential: a cached schema version or a recorded
    # verification result cannot establish where a trigger is attached.
    actual = _rollup_capture_catalogue(connection)
    missing = _rollup_capture_missing_triggers(actual)
    obsolete = _rollup_capture_obsolete_triggers(actual)
    for name, sql in missing:
        _rollup_capture_replace_trigger(connection, name, sql)
    for name in obsolete:
        connection.execute(f"DROP TRIGGER {_rollup_capture_identifier(name)}")
    changed = bool(len(missing) + len(obsolete))
    if changed:
        # A missing or altered trigger implies that an arbitrary interval of
        # writes may be absent from the journal. A previously published
        # frontier cannot bridge that interval, even after the repair succeeds.
        connection.execute(f"DELETE FROM {ROLLUP_FRONTIER_TABLE}")
    return changed


def _rollup_capture_missing_triggers(actual):
    """Find owned definitions missing from, or changed on, the live table."""
    return [(name, sql) for name, sql in _rollup_capture_trigger_statements().items()
            if actual.get(name) != sql]


def _rollup_capture_obsolete_triggers(actual):
    """Remove the previous staging mechanism on databases upgraded in place."""
    return [f"rollup_capture_stage_{action}" for action in ("insert", "update")
            if f"rollup_capture_stage_{action}" in actual]


def retire_rollup_dirty_triggers_for_cutover(connection):
    """Release names moved to the backup and force dirty-day trigger convergence."""
    for name in _CUTOVER_RETIRED_TRIGGERS:
        occupant = connection.execute("SELECT tbl_name FROM sqlite_schema WHERE type='trigger' AND name=?",
                                      (name,)).fetchone()
        if occupant and occupant[0] == "spend_events_precutover":
            connection.execute(f"DROP TRIGGER {_rollup_capture_identifier(name)}")
    connection.execute("CREATE TABLE IF NOT EXISTS rollup_trigger_schema "
                       "(singleton INTEGER PRIMARY KEY, revision INTEGER NOT NULL)")
    connection.execute("DELETE FROM rollup_trigger_schema")


def initialize_rollup_change_capture(connection):
    """Install on the live table; a changed trigger invalidates the published frontier."""
    connection.execute(f"CREATE TABLE IF NOT EXISTS {ROLLUP_CHANGE_TABLE} ("
                       "sequence INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, "
                       "org TEXT, team TEXT, project_primary TEXT)")
    connection.execute(f"CREATE TABLE IF NOT EXISTS {ROLLUP_FRONTIER_TABLE} ("
                       "singleton INTEGER PRIMARY KEY CHECK(singleton=1), published_sequence INTEGER NOT NULL)")
    connection.execute(f"CREATE TABLE IF NOT EXISTS {ROLLUP_PUBLISHER_LEASE_TABLE} ("
                       "singleton INTEGER PRIMARY KEY CHECK(singleton=1), owner TEXT NOT NULL UNIQUE)")
    connection.execute(f"CREATE TABLE IF NOT EXISTS {ROLLUP_CAPTURE_TRUST_TABLE} ("
                       "singleton INTEGER PRIMARY KEY CHECK(singleton=1), schema_version INTEGER, "
                       "fingerprint TEXT, reason TEXT)")
    connection.execute(f"INSERT OR IGNORE INTO {ROLLUP_CAPTURE_TRUST_TABLE}(singleton) VALUES (1)")
    previous = connection.execute(f"SELECT schema_version,fingerprint FROM {ROLLUP_CAPTURE_TRUST_TABLE} "
                                  "WHERE singleton=1").fetchone()
    before = connection.execute("PRAGMA schema_version").fetchone()[0]
    changed = _rollup_capture_install(connection)
    connection.execute("DROP TABLE IF EXISTS rollup_capture_candidate")
    version = connection.execute("PRAGMA schema_version").fetchone()[0]
    if changed or previous[1] != ROLLUP_CAPTURE_VERIFICATION_FORMAT or previous[0] != before:
        # A changed schema counter can conceal a trigger drop and recreation
        # between observations. Conservatively require a full rebuild even
        # when the current declarations happen to match again.
        connection.execute(f"UPDATE {ROLLUP_CAPTURE_TRUST_TABLE} SET reason=? WHERE singleton=1",
                           ("full rebuild required",))
    connection.execute(f"UPDATE {ROLLUP_CAPTURE_TRUST_TABLE} SET schema_version=?,fingerprint=? WHERE singleton=1",
                       (version, ROLLUP_CAPTURE_VERIFICATION_FORMAT))


def reverify_rollup_capture(connection):
    """Restore owned triggers after the caller has rebuilt any untrusted interval."""
    # The savepoint keeps repair and the trust record in one transaction. A
    # repair itself requires another rebuild: writes may have been missed up
    # to the point at which the triggers were installed.
    connection.execute("SAVEPOINT rollup_capture_verification")
    try:
        changed = _rollup_capture_install(connection)
        version = connection.execute("PRAGMA schema_version").fetchone()[0]
        connection.execute(f"UPDATE {ROLLUP_CAPTURE_TRUST_TABLE} SET schema_version=?,fingerprint=?,reason=? "
                           "WHERE singleton=1", (version, ROLLUP_CAPTURE_VERIFICATION_FORMAT,
                                                 "full rebuild required" if changed else None))
        connection.execute("RELEASE SAVEPOINT rollup_capture_verification")
    except BaseException:
        connection.execute("ROLLBACK TO SAVEPOINT rollup_capture_verification")
        connection.execute("RELEASE SAVEPOINT rollup_capture_verification")
        raise


def rollup_capture_trust(connection):
    """Check the schema counter and owned trigger definitions in the caller's snapshot."""
    record = connection.execute(f"SELECT schema_version,reason,fingerprint FROM {ROLLUP_CAPTURE_TRUST_TABLE} "
                                "WHERE singleton=1").fetchone()
    if not _rollup_capture_record_current(record):
        return False, "full rebuild required"
    version = connection.execute("PRAGMA schema_version").fetchone()[0]
    if version != record[0]:
        return _rollup_capture_changed_schema_trust(connection)
    return (False, record[1]) if record[1] else (True, None)


def _rollup_capture_record_current(record):
    """Do not treat a record certified by the earlier verifier as current."""
    return record is not None and record[2] == ROLLUP_CAPTURE_VERIFICATION_FORMAT


def _rollup_capture_changed_schema_trust(connection):
    """A schema change may have hidden writes even if trigger definitions were restored."""
    actual = _rollup_capture_catalogue(connection)
    changed = any(actual.get(name) != sql for name, sql in _rollup_capture_trigger_statements().items())
    return False, "full rebuild required: " + ("capture triggers changed" if changed else "schema changed")


def claim_rollup_publisher(connection, owner):
    """Claim the database singleton; a competing claim raises IntegrityError."""
    connection.execute(f"INSERT INTO {ROLLUP_PUBLISHER_LEASE_TABLE}(singleton,owner) VALUES (1,?)", (owner,))


def release_rollup_publisher(connection, owner):
    """Release only the named owner's claim."""
    return connection.execute(f"DELETE FROM {ROLLUP_PUBLISHER_LEASE_TABLE} WHERE singleton=1 AND owner=?",
                              (owner,)).rowcount


def advance_rollup_published_frontier(connection, owner, sequence):
    """Publish only while the supplied owner holds the database singleton."""
    cursor = connection.execute(
        f"INSERT INTO {ROLLUP_FRONTIER_TABLE}(singleton,published_sequence) "
        f"SELECT 1,? WHERE EXISTS (SELECT 1 FROM {ROLLUP_PUBLISHER_LEASE_TABLE} WHERE singleton=1 AND owner=?) "
        "ON CONFLICT(singleton) DO UPDATE SET published_sequence=excluded.published_sequence",
        (sequence, owner))
    if cursor.rowcount != 1:
        raise sqlite3.IntegrityError("rollup publisher does not own the lease")


ROLLUP_RETIRED_DRAIN_BATCH_ROWS = 10000


def activate_receipt_change_tracking(connection):
    """Enable a durable receipt consumer; a complete initial rebuild is still required."""
    connection.execute(f"CREATE TABLE IF NOT EXISTS {RECEIPT_CHANGE_FRONTIER_TABLE} "
                       "(singleton INTEGER PRIMARY KEY CHECK(singleton=1), sequence INTEGER NOT NULL)")
    connection.execute(f"INSERT OR IGNORE INTO {RECEIPT_CHANGE_FRONTIER_TABLE} VALUES (1,0)")
    initialize_rollup_change_capture(connection)
    connection.execute(f"CREATE TABLE IF NOT EXISTS {RECEIPT_EVENT_IDENTITY_TABLE} "
                       "(sequence INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL)")
    connection.execute(f"CREATE TABLE IF NOT EXISTS {RECEIPT_IDENTITY_FRONTIER_TABLE} "
                       "(singleton INTEGER PRIMARY KEY CHECK(singleton=1), sequence INTEGER NOT NULL, "
                       "schema_version INTEGER)")
    initial = connection.execute(f"INSERT OR IGNORE INTO {RECEIPT_IDENTITY_FRONTIER_TABLE} "
                                 "VALUES (1,0,NULL)").rowcount
    for action, references in _CAPTURE_ACTIONS:
        name = f"receipt_identity_capture_{action}"
        body = " ".join(f"INSERT INTO {RECEIPT_EVENT_IDENTITY_TABLE}(event_id) VALUES ({ref}.id);"
                        for ref in references)
        connection.execute(f"CREATE TRIGGER IF NOT EXISTS {name} AFTER {action.upper()} "
                           f"ON spend_events BEGIN {body} END")
    connection.execute(f"CREATE TRIGGER IF NOT EXISTS receipt_identity_capture_insert_rowid "
                       f"BEFORE INSERT ON spend_events BEGIN INSERT INTO {RECEIPT_EVENT_IDENTITY_TABLE}(event_id) "
                       "SELECT id FROM spend_events WHERE rowid=NEW.rowid AND id IS NOT NULL; END")
    connection.execute(f"CREATE TRIGGER IF NOT EXISTS receipt_identity_capture_update_rowid "
                       f"BEFORE UPDATE ON spend_events BEGIN INSERT INTO {RECEIPT_EVENT_IDENTITY_TABLE}(event_id) "
                       "SELECT id FROM spend_events WHERE rowid=NEW.rowid AND rowid!=OLD.rowid "
                       "AND id IS NOT NULL; END")
    if initial:
        version = connection.execute("PRAGMA schema_version").fetchone()[0]
        connection.execute(f"UPDATE {RECEIPT_IDENTITY_FRONTIER_TABLE} SET schema_version=? WHERE singleton=1",
                           (version,))


def receipt_change_frontier(connection):
    """Return the last receipt change sequence included in a published snapshot."""
    row = connection.execute(f"SELECT sequence FROM {RECEIPT_CHANGE_FRONTIER_TABLE} WHERE singleton=1").fetchone()
    if row is None:
        raise sqlite3.IntegrityError("receipt change tracking is not active")
    return row[0]


def read_receipt_change_batch(connection, *, batch_rows=ROLLUP_RETIRED_DRAIN_BATCH_ROWS):
    """Read the next bounded batch without advancing the durable frontier."""
    if batch_rows <= 0:
        raise ValueError("batch_rows must be positive")
    return connection.execute(
        f"SELECT sequence,day,org,team,project_primary FROM {ROLLUP_CHANGE_TABLE} "
        "WHERE sequence>? ORDER BY sequence LIMIT ?",
        (receipt_change_frontier(connection), batch_rows)).fetchall()


def read_receipt_event_identity_batch(connection, *, batch_rows=ROLLUP_RETIRED_DRAIN_BATCH_ROWS):
    """Read identities to reconcile against current rows, including both sides of an id change."""
    if batch_rows <= 0:
        raise ValueError("batch_rows must be positive")
    frontier, version = connection.execute(f"SELECT sequence,schema_version FROM {RECEIPT_IDENTITY_FRONTIER_TABLE} "
                                           "WHERE singleton=1").fetchone()
    if version != connection.execute("PRAGMA schema_version").fetchone()[0]:
        raise sqlite3.IntegrityError("receipt identity capture requires a rebuild after schema changes")
    return connection.execute(f"SELECT sequence,event_id FROM {RECEIPT_EVENT_IDENTITY_TABLE} "
                              "WHERE sequence>? ORDER BY sequence LIMIT ?",
                              (frontier, batch_rows)).fetchall()


def advance_receipt_identity_frontier(connection, sequence):
    """Commit the identity cursor together with the caller's aggregate updates."""
    current = connection.execute(f"SELECT sequence FROM {RECEIPT_IDENTITY_FRONTIER_TABLE} "
                                 "WHERE singleton=1").fetchone()[0]
    exists = connection.execute(f"SELECT 1 FROM {RECEIPT_EVENT_IDENTITY_TABLE} WHERE sequence=?",
                                (sequence,)).fetchone()
    if sequence < current or (sequence != current and not exists):
        raise ValueError("receipt identity frontier must reference a retained change")
    connection.execute(f"UPDATE {RECEIPT_IDENTITY_FRONTIER_TABLE} SET sequence=? WHERE singleton=1", (sequence,))


def advance_receipt_change_frontier(connection, sequence):
    """Checkpoint in the caller's transaction alongside its projection updates."""
    current = receipt_change_frontier(connection)
    exists = connection.execute(f"SELECT 1 FROM {ROLLUP_CHANGE_TABLE} WHERE sequence=?", (sequence,)).fetchone()
    if sequence < current or (sequence != current and not exists):
        raise ValueError("receipt frontier must reference a retained change")
    connection.execute(f"UPDATE {RECEIPT_CHANGE_FRONTIER_TABLE} SET sequence=? WHERE singleton=1", (sequence,))


def drain_retired_rollup_journal_batch(connection, *, batch_rows=ROLLUP_RETIRED_DRAIN_BATCH_ROWS):
    """Retire unused capture and delete one bounded sequence-ordered batch atomically."""
    if batch_rows <= 0:
        raise ValueError("batch_rows must be positive")
    connection.execute("BEGIN IMMEDIATE")
    try:
        active = connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?",
            (RECEIPT_CHANGE_FRONTIER_TABLE,)).fetchone()
        if active:
            connection.commit()
            return 0
        for name in _rollup_capture_trigger_statements():
            connection.execute(f"DROP TRIGGER IF EXISTS {_rollup_capture_identifier(name)}")
        exists = connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?",
            (ROLLUP_CHANGE_TABLE,)).fetchone()
        deleted = 0
        if exists:
            deleted = connection.execute(
                f"DELETE FROM {ROLLUP_CHANGE_TABLE} WHERE sequence IN "
                f"(SELECT sequence FROM {ROLLUP_CHANGE_TABLE} ORDER BY sequence LIMIT ?)",
                (batch_rows,)).rowcount
        connection.commit()
        return deleted
    except BaseException:
        connection.rollback()
        raise
