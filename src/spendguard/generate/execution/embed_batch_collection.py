"""Stream and validate collected embedding batch vectors."""


def stream_embed_batch_collection(batch_id, *, intent, model=None):
    """Stream (custom_id, vector, info), without recording spend.

    Completed batches stream output and error files, followed by MISSING rows for
    submitted IDs absent from both. Expired, cancelled and failed batches do the
    same before raising BatchTerminalError with state, full vendor reason and
    yielded, failed and missing counts. In-progress batches yield nothing and
    raise BatchNotFinishedError. If IDs cannot be recovered, a count discrepancy
    is surfaced as an anonymous MISSING row. Base64 uses native-endian IEEE
    float32, matching openai/lib/_parsing/_embeddings.py:35-37 in this venv.
    Multi-item anomalies retain the complete body, including all vectors.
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
    # SQLite's temporary database is deleted on close and bounds memory even for large batches.
    import sqlite3
    seen = sqlite3.connect("")
    try:
        seen.execute("CREATE TABLE seen (cid TEXT PRIMARY KEY)")
        yielded = failed = missing = 0
        for file_id in filter(None, file_ids):
            for cid, body, error in corpus.resolve__stream_openai_batch_rows(client, file_id):
                if cid is not None:
                    seen.execute("INSERT OR IGNORE INTO seen VALUES (?)", (cid,))
                vector, info = (None, error) if error is not None else corpus.interpret_embed_batch_body(body)
                yielded += 1
                failed += int(vector is None)
                yield cid, vector, info
        input_counts = {"total": 0}
        for cid in corpus.stream_missing_embed_ids(client, batch, seen, input_counts):
            missing += 1
            yield cid, None, {"error": "MISSING"}
        counts = getattr(batch, "request_counts", None)
        total = getattr(counts, "total", None) if counts is not None else None
        if total is not None:
            known = input_counts["total"] if getattr(batch, "input_file_id", None) else (
                seen.execute("SELECT COUNT(*) FROM seen").fetchone()[0])
            unidentified = max(0, total - known)
            missing += unidentified
            if unidentified:
                yield None, None, {"error": "MISSING", "count": unidentified, "ids": "unavailable"}
        if terminal:
            raise corpus.BatchTerminalError(batch_id, state, corpus.batch_vendor_errors(batch),
                                            yielded=yielded, failed=failed, missing=missing,
                                            output_available=any(file_ids))
    finally:
        seen.close()
