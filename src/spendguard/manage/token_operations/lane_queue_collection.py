QUEUE_HANDOFF_CLAIM_FIELD = "_queue_claim"


"""Transactional result acknowledgement and compact queue outcome history."""


def ensure_queue_collection_schema(connection):
    """Add collection state without changing existing queue rows' ownership."""
    columns = {row[1] for row in connection.execute("PRAGMA table_info(lane_queue)")}
    if "claim_tokens" not in columns:
        connection.execute("ALTER TABLE lane_queue ADD COLUMN claim_tokens TEXT")
    if "has_plain_submitter" not in columns:
        connection.execute("ALTER TABLE lane_queue ADD COLUMN has_plain_submitter INTEGER NOT NULL DEFAULT 1")
    connection.execute("""CREATE TABLE IF NOT EXISTS lane_queue_outcome(
        id INTEGER PRIMARY KEY, intent TEXT, fingerprint TEXT, lane TEXT, model TEXT,
        disposition TEXT, failure_reason TEXT, prompt_bytes INTEGER, result_bytes INTEGER,
        enqueue_ts TEXT, finish_ts TEXT, collect_ts TEXT, submitters_served INTEGER,
        ledger_reference TEXT, claim_tokens TEXT)""")
    outcome_columns = {row[1] for row in connection.execute("PRAGMA table_info(lane_queue_outcome)")}
    if "claim_tokens" not in outcome_columns:
        connection.execute("ALTER TABLE lane_queue_outcome ADD COLUMN claim_tokens TEXT")
    connection.execute("CREATE INDEX IF NOT EXISTS lane_queue_outcome_fingerprint_collected ON lane_queue_outcome(fingerprint,collect_ts)")
    connection.execute("CREATE INDEX IF NOT EXISTS lane_queue_outcome_collected ON lane_queue_outcome(collect_ts)")



def queue_collection_submission_counters(connection):
    """Derive submission, in-flight join, and post-collection reuse counts."""
    return connection.execute("""WITH records AS (
        SELECT fingerprint, created_ts AS enqueue_ts, claim_tokens FROM lane_queue
        UNION ALL
        SELECT fingerprint, enqueue_ts, claim_tokens FROM lane_queue_outcome
    )
    SELECT COUNT(*),
        COALESCE(SUM(COALESCE(json_extract(claim_tokens, '$.inflight_joins'), 0)), 0),
        COALESCE(SUM(COALESCE(json_extract(claim_tokens, '$.finished_joins'), 0)), 0),
        COALESCE(SUM(EXISTS (SELECT 1 FROM lane_queue_outcome o
            WHERE o.fingerprint=records.fingerprint AND o.collect_ts<records.enqueue_ts)), 0)
    FROM records""").fetchone()


def retain_expired_queue_outcomes(connection, row_ids, collected_at):
    """Keep compact outcomes when uncollected terminal rows age out."""
    connection.executemany("""INSERT OR IGNORE INTO lane_queue_outcome
        (id,intent,fingerprint,lane,model,disposition,failure_reason,prompt_bytes,result_bytes,
         enqueue_ts,finish_ts,collect_ts,submitters_served,ledger_reference,claim_tokens)
        SELECT id,intent,fingerprint,lane,COALESCE(batch_model,
            CASE WHEN json_valid(result_payload) THEN json_extract(result_payload,'$.model') END),
            state,terminal_reason,length(CAST(COALESCE(task,'') AS BLOB))+
            length(CAST(COALESCE(system,'') AS BLOB)),
            length(CAST(COALESCE(result_payload,result,'') AS BLOB)),created_ts,
            COALESCE(terminal_ts,updated_ts),?,0,NULL,claim_tokens FROM lane_queue WHERE id=?""",
        [(collected_at, row_id) for row_id in row_ids])


def append_queue_claim(cursor, row_id, state, stored_claims, has_plain_submitter):
    """Store all claims, including acknowledged tombstones; NULL marks a legacy row."""
    import datetime
    import json
    import uuid
    token = uuid.uuid4().hex
    claims = json.loads(stored_claims) if stored_claims is not None else {"legacy": not has_plain_submitter, "tokens": {}}
    claims["tokens"][token] = False
    join_field = "finished_joins" if state == "done" else "inflight_joins"
    claims[join_field] = claims.get(join_field, 0) + 1
    claims.setdefault("submitted", {})[token] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    cursor.execute("UPDATE lane_queue SET claim_tokens=? WHERE id=?", (json.dumps(claims), row_id))
    return {"id": row_id, "claim_token": token}, json.dumps(claims)


def collected_queue_claim_status(connection, row_id, token):
    """Recognize retried claims from the outcome's durable token tombstones."""
    import json
    outcome = connection.execute("SELECT claim_tokens,disposition FROM lane_queue_outcome WHERE id=?", (row_id,)).fetchone()
    if not outcome:
        return "row_missing"
    if outcome[1] == "prompt_expired":
        return "prompt expired; resubmit"
    tokens = json.loads(outcome[0])["tokens"] if outcome[0] else {}
    return "acknowledged" if token in tokens else "foreign_claim_token"


def validate_queue_collection_claim(connection, row_id, token, row):
    """Validate a claim against the row read under the collection lock."""
    import json
    if not row:
        return None, collected_queue_claim_status(connection, row_id, token)
    if row[0] == "prompt_expired":
        return None, "prompt expired; resubmit"
    if row[1] is None:
        return None, "legacy_claims_unknown"
    storage = json.loads(row[1])
    if storage["legacy"]:
        return None, "legacy_claims_unknown"
    if token not in storage["tokens"]:
        return None, "foreign_claim_token"
    return storage, None


def acknowledge_queue_result_claims(lane_queue, handles, include_results=False):
    """Acknowledge individual claims and atomically collect the last finished claim."""
    import json
    # Claims are durable and independent even when several callers share one row.
    # A duplicate acknowledgement must not release a different caller's claim.
    # Inserting the outcome and deleting the payload share the same transaction,
    # so an interrupted commit leaves either the payload or its compact outcome.
    results = []
    with lane_queue._queue_op() as connection:
        connection.execute("BEGIN IMMEDIATE")
        for handle in handles or ():
            row_id = handle["id"] if isinstance(handle, dict) else handle
            token = handle.get("claim_token") if isinstance(handle, dict) else None
            if token is None:
                results.append({"id": row_id, "reason": "claim_token_required"})
                continue
            row = connection.execute("SELECT state,claim_tokens,has_plain_submitter,result,task,system,result_payload,result_gap FROM lane_queue WHERE id=?", (row_id,)).fetchone()
            claim_storage, reason = validate_queue_collection_claim(connection, row_id, token, row)
            if reason:
                results.append({"id": row_id, "reason": reason})
                continue
            claims = claim_storage["tokens"]
            if row[0] not in ("done", "failed"):
                results.append({"id": row_id, "reason": "row_not_finished"})
                continue
            snapshot = {"state": row[0], "result": lane_queue._read_queue_result(row_id, row[3], row[6], row[7]),
                        "task": row[4], "system": row[5]}
            if include_results and snapshot["result"].get("_gap"):
                results.append({"id": row_id, "reason": "result_gap", "snapshot": snapshot})
                continue
            claims[token] = True
            if all((*claims.values(), not row[2])):
                connection.execute("""INSERT INTO lane_queue_outcome
                    (id,intent,fingerprint,lane,model,disposition,failure_reason,prompt_bytes,result_bytes,
                     enqueue_ts,finish_ts,collect_ts,submitters_served,ledger_reference,claim_tokens)
                    SELECT id,intent,fingerprint,lane,COALESCE(batch_model, CASE WHEN json_valid(result_payload) THEN json_extract(result_payload,'$.model') END),state,terminal_reason,
                        length(CAST(COALESCE(task,'') AS BLOB))+length(CAST(COALESCE(system,'') AS BLOB)),
                        length(CAST(COALESCE(result_payload,result,'') AS BLOB)),created_ts,
                        COALESCE(terminal_ts,updated_ts),?,?,NULL,? FROM lane_queue WHERE id=?""",
                    (lane_queue._utcnow().isoformat(), len(claims), json.dumps(claim_storage), row_id))
                connection.execute("DELETE FROM lane_queue WHERE id=?", (row_id,))
            else:
                connection.execute("UPDATE lane_queue SET claim_tokens=? WHERE id=?", (json.dumps(claim_storage), row_id))
            response = {"id": row_id, "reason": "acknowledged"}
            if include_results:
                response["snapshot"] = snapshot
            results.append(response)
        connection.commit()
    return results


def queue_collection_outcome_status(connection, row_id):
    """Return the compact disposition after a collected row has left the queue."""
    row = connection.execute("SELECT disposition,failure_reason,enqueue_ts,finish_ts FROM lane_queue_outcome WHERE id=?",
                             (row_id,)).fetchone()
    if not row:
        return None
    reason_count = connection.execute("SELECT COUNT(*) FROM lane_queue_outcome "
                                      "WHERE disposition='failed' AND failure_reason IS ?", (row[1],)).fetchone()[0] if row[0] == "failed" else 0
    reason = "prompt expired; resubmit" if row[0] == "prompt_expired" else row[1]
    return {"id": row_id, "disposition": row[0], "reason": reason, "reason_count": reason_count, "created_ts": row[2],
            "updated_ts": row[3], "lease_until": None, "deadline_ts": None, "source": "outcome"}


def purge_queue_collection_outcomes(lane_queue, cutoff, chunk):
    """Apply the queue's terminal retention to compact collection history."""
    while True:
        with lane_queue._queue_op() as connection:
            cursor = connection.execute(
                "DELETE FROM lane_queue_outcome WHERE id IN (SELECT id FROM lane_queue_outcome "
                "WHERE collect_ts<? AND NOT EXISTS (SELECT 1 FROM lane_queue WHERE lane_queue.id=lane_queue_outcome.id) "
                "ORDER BY collect_ts LIMIT ?)", (cutoff, chunk))
            removed = cursor.rowcount
            connection.commit()
        if removed < chunk:
            break


SUBMISSION_HEARTBEAT_LEASE_FRACTION = 0.25


def heartbeat_submission_queue_claims(lane_queue, claims, lease_seconds, stop):
    """Keep each live fan's durable claims owned until its coordinator finishes."""
    import sys
    while not stop.wait(lease_seconds * SUBMISSION_HEARTBEAT_LEASE_FRACTION):
        try:
            lane_queue.renew_queue_claim_leases(claims, lease_seconds)
        except Exception as error:
            print("[spendguard] queue heartbeat failed: %s" % error, file=sys.stderr, flush=True)


def release_submission_queue_claims(lane_queue, claims, results):
    """Settle all fan-owned rows; unfinished work cannot become a later retry."""
    for index, claim in enumerate(claims):
        result = results[index] if index < len(results) and isinstance(results[index], dict) else {"error": "fan ended without result"}
        lane_queue.settle(claim["id"], result, worker=claim["worker"], lease_until=claim["lease_until"],
                          owner_finished=not result.get("text") and result.get("reason") != "queued_batch")


def submit_coalesced_queue_results(lane_queue, intent, tasks, system, reasoning, priority, sla_class, deadline_ts,
                                   stop_at, bulk_kwargs, require_writer_live):
    """Claim pending requests, run only claims won here, and wait for other owners' results."""
    import sys
    import time

    claims = lane_queue._enqueue_leased(intent, tasks, system=system, reasoning=reasoning, priority=priority,
                                        sla_class=sla_class, deadline_ts=deadline_ts, gate_sig=bulk_kwargs.get("gate_sig"),
                                        return_claims=True)
    ids = [claim["id"] for claim in claims]
    try:
        require_writer_live()
    except BaseException:
        release_submission_queue_claims(lane_queue, claims, [])
        raise
    if len(ids) != len(tasks):
        if ids:
            release_submission_queue_claims(lane_queue, claims, [])
            raise RuntimeError("partial queue enqueue; refusing to duplicate existing work")
        print("[spendguard] durable queue unavailable; refusing duplicate execution", file=sys.stderr)
        results = [{"error": "durable queue unavailable", "served_via": "queue_unavailable"} for _ in tasks]
        return ids, results, False, []
    import threading
    lease_seconds = float(lane_queue._qcfg("queue_lease_s", lane_queue.LEASE_S_DEFAULT))
    heartbeat_stop = threading.Event()
    heartbeat = threading.Thread(target=heartbeat_submission_queue_claims,
                                 args=(lane_queue, claims, lease_seconds, heartbeat_stop), daemon=True)
    heartbeat.start()
    try:
        results = lane_queue.routing_accessors.resolve_bulk_delegate(tasks, intent, system=system,
            reasoning=reasoning, deadline_s=max(0, stop_at-time.monotonic()), record_route=False,
            admission_callback=lambda index: lane_queue.admit_queue_owned_row(claims[index]), **bulk_kwargs)
    except BaseException:
        heartbeat_stop.set()
        heartbeat.join()
        release_submission_queue_claims(lane_queue, claims, [])
        raise
    heartbeat_stop.set()
    heartbeat.join()
    release_submission_queue_claims(lane_queue, claims, results)
    for index, (claim, result) in enumerate(zip(claims, results)):
        response = lane_queue.acknowledge_collected_results([claim], include_results=True)[0]
        if "snapshot" in response:
            results[index] = response["snapshot"]["result"]
        elif not lane_queue.queue_claim_still_owned(claim) and response.get("reason") == "row_not_finished":
            results[index] = {"error": "queue lost lease", "served_via": "queue_pending"}
    return ids, results, True, []


def settle_collectable_queue_result(lane_queue, row_id, result):
    """Only a successful settlement observed terminal may release this claim."""
    if not lane_queue.settle(row_id, result if isinstance(result, dict) else {"error": "no result"}):
        return False
    return lane_queue.row_results([row_id]).get(row_id, {}).get("state") in ("done", "failed")


def claim_coalesced_queue_rows(lane_queue, ids, tasks, deadline_s):
    """Atomically claim only pending rows, leaving another worker's work alone."""
    import os
    tasks_by_id = dict(zip(ids, tasks))
    rows = lane_queue.lease(len(tasks_by_id), worker="submit-%d" % os.getpid(),
                            lease_s=deadline_s, row_ids=tasks_by_id)
    return [(row["id"], tasks_by_id[row["id"]]) for row in rows]


def await_coalesced_queue_results(lane_queue, outstanding, resolved, stop_at):
    """Read terminal results until the submission deadline, leaving unresolved claims intact."""
    import time
    while outstanding and time.monotonic() < stop_at:
        for row_id, info in lane_queue.row_results(outstanding).items():
            if info["state"] in ("done", "failed", "prompt_expired"):
                resolved[row_id] = info["result"]
                outstanding.remove(row_id)
        if outstanding:
            time.sleep(min(lane_queue.IDLE_SLEEP_DEFAULT, max(0, stop_at-time.monotonic())))
    for row_id in outstanding:
        resolved[row_id] = {"error": "queue result deadline exceeded", "served_via": "queue_pending"}
    return outstanding


def find_collected_queue_outcome_ids(expected, recorded, status_reader):
    """Find collected rows that still prove a manifest reached a terminal state."""
    return [rid for rid in set(expected) - recorded.keys()
            if status_reader(rid).get("source") == "outcome"]


def collect_queue_manifest_results(lane_queue, manifest):
    """Read a whole manifest and acknowledge only terminal entries carrying claims."""
    entries = list(manifest)
    ids = [entry for entry in entries if not isinstance(entry, dict)]
    results = lane_queue.row_results(ids)
    claims = [entry for entry in entries if isinstance(entry, dict)]
    for response in lane_queue.acknowledge_collected_results(claims, include_results=True):
        if "snapshot" in response:
            results[response["id"]] = response["snapshot"]
        elif response.get("reason") == "prompt expired; resubmit":
            results[response["id"]] = {"state": "prompt_expired", "result": {"error": response["reason"]},
                                       "task": None, "system": None}
    return results


def run_coalesced_storm_batch(lane_queue, items, intent, model, poll_interval, max_poll, submit_batch, poll_batch):
    """Offload only rows claimed here and collect every submitter's result."""
    import sys

    items = list(items)
    if not items:
        return {}
    claims = lane_queue._enqueue_leased(intent, [task for _, task in items], sla_class="batch", return_claims=True)
    ids = [claim["id"] for claim in claims]
    if len(ids) != len(items):
        print("[spendguard] durable batch queue unavailable; refusing duplicate execution", file=sys.stderr)
        return {cid: {"error": "durable batch queue unavailable"} for cid, _ in items}
    claimed = list(zip(claims, [task for _, task in items]))
    resolved = {}
    if claimed:
        resolved.update(offload_claimed_storm_rows(lane_queue, submit_batch, claimed, intent, model))
    # A deadline response is not a collection: retain every unfinished claim.
    # A late batch completion must remain available to a future collector.
    pending = set(ids) - set(resolved)
    poll_coalesced_storm_rows(lane_queue, pending, resolved, model, poll_interval, max_poll, poll_batch)
    terminal = {rid for rid, info in lane_queue.row_results(set(ids) - pending).items()
                if info["state"] in ("done", "failed")}
    return {cid: (resolved[claim["id"]] | {QUEUE_HANDOFF_CLAIM_FIELD: claim})
            if claim["id"] in terminal else resolved[claim["id"]]
            for (cid, _), claim in zip(items, claims)}


def offload_claimed_storm_rows(lane_queue, submit_batch, claimed, intent, model):
    """Record an offload failure for each row owned by this caller."""
    rows = [{**claim, "task": task} for claim, task in claimed]
    offload = submit_batch(intent, rows, model)
    if offload.get("batch_id") or offload.get("batch_ids"):
        return {}
    error = "offload: %s" % (offload.get("error") or "offload produced no batch_id")
    settled = {}
    for claim, _ in claimed:
        if lane_queue.settle(claim["id"], {"error": error}, worker=claim["worker"], lease_until=claim["lease_until"]):
            settled[claim["id"]] = {"text": None, "status_code": None, "error": error}
    return settled


def poll_coalesced_storm_rows(lane_queue, pending, resolved, model, poll_interval, max_poll, poll_batch):
    """Poll each unique row while retaining a claim for every timed-out submitter."""
    import time
    deadline = time.monotonic() + max_poll
    while pending and time.monotonic() < deadline:
        for rid, info in lane_queue.row_results(pending).items():
            if info["state"] in ("done", "failed", "prompt_expired"):
                resolved[rid] = info["result"]
                pending.remove(rid)
        if pending:
            poll_batch(model)
            time.sleep(min(poll_interval, max(0, deadline - time.monotonic())))
    for rid in pending:
        resolved[rid] = {"text": None, "status_code": None, "served_via": "batch_pending",
                         "error": "durable batch poll ceiling (max_poll_s=%.0fs) — still pending" % max_poll}
