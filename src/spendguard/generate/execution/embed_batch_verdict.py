"""Judge indexed embedding rows and determine collection completeness."""

import json


def _validate_embed_vectors(body, expected):
    """Check every index and vector, preserving the original body on failure."""
    from spendguard.store.call_corpus import interpret_embed_batch_body
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list) or not data:
        return None
    vectors = []
    for item in data:
        if not isinstance(item, dict) or type(item.get("index")) is not int:
            return None
        vector, _ = interpret_embed_batch_body({"data": [item]})
        if vector is None:
            return None
        vectors.append((item["index"], vector))
    vectors.sort(key=lambda item: item[0])
    if [item[0] for item in vectors] != list(range(len(vectors))) or (expected is not None and len(vectors) != expected):
        return None
    return vectors


def _judge_embed_vendor_row(index, kind, cid, body, error, row, requests_known):
    """Judge a row against the fully populated join index."""
    counts = index.execute("SELECT outputs, errors FROM id_counts WHERE cid = ?", (cid,)).fetchone()
    if kind == "output" and counts and counts[0] > 1:
        return None, {"error": "DUPLICATE_OUTPUT_ID", "row": row}
    if counts and counts[0] and counts[1]:
        return None, {"error": "ID_IN_OUTPUT_AND_ERROR", "row": row}
    if error is not None:
        return None, {**error, "row": row}
    submitted = index.execute("SELECT count FROM submitted WHERE cid = ?", (cid,)).fetchone() if requests_known else None
    if requests_known and not submitted:
        return None, {"error": "UNSUBMITTED_ID", "row": row}
    if kind == "error":
        return None, {"error": "ERROR_FILE_ROW", "row": row}
    vectors = _validate_embed_vectors(body, submitted[0] if submitted else None)
    if vectors is None:
        return None, {"error": "INVALID_EMBEDDING_RESPONSE", "row": row}
    return vectors, {"usage": body.get("usage") or {}}


def _prepare_embed_collection(index, requests_known, reasons, batch):
    """Judge all rows and compute the one completeness verdict before emission."""
    index.execute("CREATE TABLE id_counts AS SELECT cid, SUM(kind = 'output') AS outputs, "
                  "SUM(kind = 'error') AS errors FROM vendor WHERE cid IS NOT NULL GROUP BY cid")
    index.execute("CREATE UNIQUE INDEX id_counts_cid ON id_counts (cid)")
    anomaly_count = 0
    cursor = index.execute("SELECT seq, kind, cid, body, error, row FROM vendor ORDER BY seq")
    for seq, kind, cid, body_json, error_json, row_json in cursor:
        body, error, row = json.loads(body_json), json.loads(error_json), json.loads(row_json)
        vectors, info = _judge_embed_vendor_row(index, kind, cid, body, error, row, requests_known)
        if vectors is None:
            anomaly_count += 1
            index.execute("INSERT INTO emissions VALUES (?, ?, ?, ?)", (seq, cid, None, json.dumps(info)))
        else:
            for vector_index, vector in vectors:
                vector_info = dict(info)
                if len(vectors) > 1:
                    vector_info["index"] = vector_index
                index.execute("INSERT INTO emissions VALUES (?, ?, ?, ?)",
                              (seq, cid, json.dumps(vector), json.dumps(vector_info)))
    if anomaly_count:
        reasons.append({"code": "ANOMALIES", "count": anomaly_count})
    missing = None
    if requests_known and not any(reason["code"] == "VENDOR_FILE_UNREADABLE" for reason in reasons):
        missing = index.execute("SELECT COUNT(*) FROM submitted WHERE cid NOT IN (SELECT cid FROM vendor WHERE cid IS NOT NULL)").fetchone()[0]
        counts = getattr(batch, "request_counts", None)
        total = getattr(counts, "total", None)
        submitted_count = index.execute("SELECT COUNT(*) FROM submitted").fetchone()[0]
        if total is not None:
            missing += max(0, total - submitted_count)
        if missing:
            reasons.append({"code": "MISSING_IDS", "count": missing})
    else:
        reasons.append({"code": "MISSING_UNKNOWN", "count": None})
    return {"state": "INCOMPLETE" if reasons else "COMPLETE", "reasons": reasons,
            "counts": {"anomalies": anomaly_count, "missing": missing}}


