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
    import spendguard.manage.admission as admission
    import spendguard.store.call_corpus as corpus
    from .execution_accessors import PROVIDERS

    if model is not None:
        provider = admission.resolve__provider_of(model)
        if not PROVIDERS.get(provider or "", {}).get("batch"):
            raise ValueError(f"{provider} does not declare embedding batch support")
    client = corpus.resolve__oai_client()
    batch = client.batches.retrieve(batch_id)
    state = getattr(batch, "status", None)
    terminal = state in {"failed", "expired", "cancelled"}
    if state != "completed" and not terminal:
        raise corpus.BatchNotFinishedError(batch_id, state)
    endpoint = getattr(batch, "endpoint", None)
    if endpoint and endpoint != "/v1/embeddings":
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
    # Error records must be available before yielding any matching output: once a
    # vector has been yielded, a later duplicate error cannot retract it.
    # SQLite stores error records on disk while the output stream remains lazy,
    # so a large collection does not require materializing all vectors in memory.
    # Matched errors are deleted and unmatched errors are yielded afterward.
    # Anonymous malformed rows are never matched, and remain independently visible.
    # A matched anomaly contains the complete output row and all matching error
    # rows, not just parsed messages, so the caller can inspect vendor evidence.
    # The ID appears once in the accounting even if there are several errors.
    import json
    output_id, error_id = file_ids
    seen.execute("CREATE TABLE errors (seq INTEGER PRIMARY KEY, cid TEXT, body TEXT, error TEXT, row TEXT)")
    if error_id and output_id:
        for cid, body, error, row in corpus.stream_embed_vendor_safely(client, error_id, corpus):
            seen.execute("INSERT INTO errors (cid, body, error, row) VALUES (?, ?, ?, ?)",
                         (cid, json.dumps(body), json.dumps(error), json.dumps(row)))
    file_id = output_id or error_id
    if file_id:
        for cid, body, error, row in corpus.stream_embed_vendor_safely(client, file_id, corpus):
            matches = list(seen.execute("SELECT seq, row FROM errors WHERE cid = ?", (cid,))) if cid else []
            if matches:
                seen.executemany("DELETE FROM errors WHERE seq = ?", [(match[0],) for match in matches])
                vector, info = None, {"error": "custom_id occurs in output and error files",
                                      "output": row, "errors": [json.loads(match[1]) for match in matches]}
            else:
                vector, info = (None, error) if error is not None else corpus.interpret_embed_batch_body(body)
            seen.execute("INSERT OR IGNORE INTO seen SELECT ? WHERE ? IS NOT NULL", (cid, cid))
            yield cid, vector, info
    for cid, body_json, error_json in seen.execute("SELECT cid, body, error FROM errors ORDER BY seq"):
        body, error = json.loads(body_json), json.loads(error_json)
        vector, info = (None, error) if error is not None else corpus.interpret_embed_batch_body(body)
        seen.execute("INSERT OR IGNORE INTO seen SELECT ? WHERE ? IS NOT NULL", (cid, cid))
        yield cid, vector, info

def embed_collection_cli_exit_code(semantic_id, result):
    """Signal partial embedding output while retaining its structured report."""
    state = result.get('state') if isinstance(result, dict) else None
    return int(semantic_id == 'embed_batch_collect' and state is not None)
