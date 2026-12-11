"""Interpret and validate one indexed embedding vendor row."""

from .embed_batch_row_validation import embed_response_has_encoded_vectors


def _validate_embed_vectors(body, expected):
    """Check every index and vector, preserving the original body on failure."""
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list) or not data:
        return None
    vectors = []
    for item in data:
        if not isinstance(item, dict) or type(item.get("index")) is not int:
            return None
        vectors.append((item["index"], item["embedding"]))
    vectors.sort(key=lambda item: item[0])
    if [item[0] for item in vectors] != list(range(len(vectors))) or (expected is not None and len(vectors) != expected):
        return None
    return vectors


def _embed_identity_conflict(index, kind, cid, row):
    """Detect duplicate and cross-file identity conflicts."""
    duplicates = index.execute("SELECT COUNT(*) FROM submitted WHERE cid = ?", (cid,)).fetchone()[0]
    if duplicates > 1:
        return {"error": "DUPLICATE_REQUEST_ID", "row": row}
    counts = index.execute("SELECT outputs, errors FROM id_counts WHERE cid = ?", (cid,)).fetchone()
    if kind == "output" and counts and counts[0] > 1:
        return {"error": "DUPLICATE_OUTPUT_ID", "row": row}
    if counts and counts[0] and counts[1]:
        return {"error": "ID_IN_OUTPUT_AND_ERROR", "row": row}
    return None


def _judge_embed_vendor_row(index, kind, cid, body, error, row, requests_known):
    """Judge a row against the fully populated join index."""
    conflict = _embed_identity_conflict(index, kind, cid, row)
    if conflict:
        return None, conflict
    if error is not None:
        return None, {**error, "row": row}
    submitted = index.execute("SELECT count FROM submitted WHERE cid = ?", (cid,)).fetchone() if requests_known else None
    if requests_known and not submitted:
        return None, {"error": "UNSUBMITTED_ID", "row": row}
    if kind == "error":
        return None, {"error": "ERROR_FILE_ROW", "row": row}
    if embed_response_has_encoded_vectors(body):
        index.execute("INSERT INTO unsupported VALUES (?, ?)", (cid, "UNSUPPORTED_VECTOR_ENCODING"))
    if index.execute("SELECT 1 FROM unsupported WHERE cid = ?", (cid,)).fetchone():
        return None, {"unsupported": True}
    vectors = _validate_embed_vectors(body, submitted[0] if submitted else None)
    if vectors is None:
        return None, {"error": "INVALID_EMBEDDING_RESPONSE", "row": row}
    return vectors, {"usage": body.get("usage") or {}}


def _contain_embed_row_interpretation(index, kind, cid, body, error, row, requests_known):
    """Name content interpretation failures while preserving the complete row."""
    try:
        return _judge_embed_vendor_row(index, kind, cid, body, error, row, requests_known)
    except (ValueError, TypeError, OverflowError, RecursionError, MemoryError) as exc:
        return None, {"error": "ROW_INTERPRETATION_FAILURE", "reason": type(exc).__name__, "row": row}


