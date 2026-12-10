"""Stream and validate collected embedding batch vectors."""


def stream_embed_batch_collection(batch_id, *, intent, model=None):
    """Stream (custom_id, vector, info), without recording spend.

    Completed batches stream output and error files, followed by MISSING rows for
    submitted IDs absent from both. Expired, cancelled and failed batches do the
    same before raising BatchTerminalError with state, full vendor reason and
    yielded, failed and missing counts. In-progress batches yield nothing and
    raise BatchNotFinishedError. If IDs cannot be recovered, a count discrepancy
    is surfaced as an anonymous MISSING row. If a vendor result file cannot
    be fully read, reachable rows are yielded with VENDOR_FILE_INCOMPLETE and
    MISSING_UNKNOWN markers. Base64 uses native-endian IEEE
    float32, matching openai/lib/_parsing/_embeddings.py:35-37 in this venv.
    Each request contains one input; multiple vectors are an anomaly with all
    vectors retained in info. Unavailable input emits MISSING_UNKNOWN and reason.
    """
    import spendguard.store.call_corpus as corpus

    client = corpus.resolve__oai_client()
    batch = client.batches.retrieve(batch_id)
    state = getattr(batch, "status", None)
    terminal = state in {"failed", "expired", "cancelled"}
    if state != "completed" and not terminal:
        raise corpus.BatchNotFinishedError(batch_id, state)
    endpoint = getattr(batch, "endpoint", None)
    if endpoint != "/v1/embeddings":
        raise ValueError(f"batch {batch_id} has endpoint {endpoint}, not embeddings")
    file_ids = (getattr(batch, "output_file_id", None), getattr(batch, "error_file_id", None))
    if not any(file_ids) and not terminal:
        raise RuntimeError(f"completed batch {batch_id} has no output or error file")
    # The temporary SQLite database is deleted on close. It bounds memory even
    # for large batches and makes input reconciliation independent of file order.
    # The seen table records IDs, not rows: the full paid data is yielded to the
    # caller, while the table supports only duplicate and missing-ID bookkeeping.
    # Always close it, including when a consumer stops iteration early or a
    # terminal batch raises after delivering its available rows.
    import sqlite3
    seen = sqlite3.connect("")
    try:
        seen.execute("CREATE TABLE seen (cid TEXT PRIMARY KEY)")
        seen.execute("CREATE TABLE conflicts (cid TEXT PRIMARY KEY)")
        yielded = failed = 0
        incomplete = False
        for cid, vector, info in _stream_embed_vendor_files(client, file_ids, seen, corpus):
            yielded += 1
            failed += int(vector is None)
            incomplete |= info.get("error") == "VENDOR_FILE_INCOMPLETE"
            yield cid, vector, info
        reconciliation = {"missing": 0}
        if incomplete:
            reconciliation["missing"] = None
            yield None, None, {"error": "MISSING_UNKNOWN", "reason": "vendor result file incomplete"}
        else:
            yield from corpus.stream_embed_reconciliation(client, batch, seen, reconciliation)
        missing = reconciliation["missing"]
        if terminal:
            raise corpus.BatchTerminalError(batch_id, state, corpus.batch_vendor_errors(batch),
                                            yielded=yielded, failed=failed, missing=missing,
                                            output_available=any(file_ids))
    finally:
        seen.close()


def _stream_embed_vendor_files(client, file_ids, seen, corpus):
    # Index errors on disk before reading output so all cross-file conflicts are
    # known before any vector is emitted. Each original row is emitted once.
    import json
    output_id, error_id = file_ids
    seen.execute("CREATE TABLE errors (seq INTEGER PRIMARY KEY, cid TEXT, body TEXT, error TEXT, row TEXT)")
    seen.execute("CREATE INDEX error_cid ON errors (cid)")
    # Index the complete error stream first; conflict detection must not depend
    # on output order or consume a match that later output rows also need.
    if error_id and output_id:
        for cid, body, error, row in corpus.stream_embed_vendor_safely(client, error_id, corpus):
            seen.execute("INSERT INTO errors (cid, body, error, row) VALUES (?, ?, ?, ?)",
                         (cid, json.dumps(body), json.dumps(error), json.dumps(row)))
    # With only an error file, stream it directly instead of duplicating it.
    file_id = output_id or error_id
    if file_id:
        for cid, body, error, row in corpus.stream_embed_vendor_safely(client, file_id, corpus):
            conflict = cid and seen.execute("SELECT 1 FROM errors WHERE cid = ? LIMIT 1", (cid,)).fetchone()
            if conflict:
                vector, info = None, {"error": "custom_id occurs in output and error files", "row": row}
                seen.execute("INSERT OR IGNORE INTO conflicts VALUES (?)", (cid,))
            else:
                vector, info = (None, error) if error is not None else corpus.interpret_embed_batch_body(body)
            seen.execute("INSERT OR IGNORE INTO seen SELECT ? WHERE ? IS NOT NULL", (cid, cid))
            yield cid, vector, info
    # Emit each stored error independently, including conflicting evidence.
    for cid, body_json, error_json, row_json in seen.execute("SELECT cid, body, error, row FROM errors ORDER BY seq"):
        body, error, row = json.loads(body_json), json.loads(error_json), json.loads(row_json)
        conflict = cid and seen.execute("SELECT 1 FROM conflicts WHERE cid = ?", (cid,)).fetchone()
        if conflict:
            vector, info = None, {"error": "custom_id occurs in output and error files", "row": row}
        else:
            vector, info = (None, error) if error is not None else corpus.interpret_embed_batch_body(body)
        seen.execute("INSERT OR IGNORE INTO seen SELECT ? WHERE ? IS NOT NULL", (cid, cid))
        yield cid, vector, info


def embed_collection_cli_exit_code(semantic_id, result):
    """Signal partial embedding output while retaining its structured report."""
    state = result.get('state') if isinstance(result, dict) else None
    return int(semantic_id == 'embed_batch_collect' and state is not None)
