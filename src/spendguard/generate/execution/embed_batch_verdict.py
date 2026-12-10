"""Judge indexed embedding rows and determine collection completeness."""

import json

from .embed_batch_row_judgment import _contain_embed_row_interpretation


def _count_embed_unsupported_rows(index, reasons):
    """Count each unsupported request ID once for each named exclusion."""
    counts = {}
    for code in ("UNSUPPORTED_INPUT_TOKEN_ARRAYS", "UNSUPPORTED_VECTOR_ENCODING"):
        count = index.execute("SELECT COUNT(DISTINCT cid) FROM unsupported WHERE code = ?", (code,)).fetchone()[0]
        counts[code.lower()] = count
        if count:
            reasons.append({"code": code, "count": count})
    return counts


def _prepare_one_embed_row(index, seq, kind, cid, requests_known):
    """Decode one row once and stage its complete set of records."""
    body_json, error_json, row_json = index.execute(
        "SELECT body, error, row FROM vendor WHERE seq = ?", (seq,)).fetchone()
    row = json.loads(row_json)
    error = json.loads(error_json)
    response = row.get("response") if isinstance(row, dict) else None
    body = response.get("body") if body_json != "null" and isinstance(response, dict) else None
    vectors, info = _contain_embed_row_interpretation(index, kind, cid, body, error, row, requests_known)
    if info.get("unsupported"):
        return 0
    if vectors is None:
        index.execute("INSERT INTO emissions VALUES (?, ?, ?, ?)", (seq, cid, None, json.dumps(info)))
        return 1
    for vector_index, vector in vectors:
        vector_info = dict(info)
        if len(vectors) > 1:
            vector_info["index"] = vector_index
        index.execute("INSERT INTO emissions VALUES (?, ?, ?, ?)",
                      (seq, cid, json.dumps(vector), json.dumps(vector_info)))
    return 0


def _prepare_embed_collection(index, requests_known, reasons, batch):
    """Judge all rows and compute the one completeness verdict before emission."""
    index.execute("CREATE TABLE id_counts (cid TEXT COLLATE BINARY, outputs INTEGER, errors INTEGER)")
    index.execute("INSERT INTO id_counts SELECT cid, SUM(kind = 'output'), "
                  "SUM(kind = 'error') FROM vendor WHERE cid IS NOT NULL GROUP BY cid COLLATE BINARY")
    index.execute("CREATE UNIQUE INDEX id_counts_cid ON id_counts (cid)")
    anomaly_count = 0
    for row_json, error in index.execute("SELECT row, error FROM invalid_requests"):
        info = {"error": "INVALID_REQUEST_ROW", "reason": error, "row": json.loads(row_json)}
        index.execute("INSERT INTO emissions VALUES (?, ?, ?, ?)", (0, None, None, json.dumps(info)))
        anomaly_count += 1
    for cid, row_json in index.execute("SELECT cid, row FROM submitted WHERE cid IN "
                                        "(SELECT cid FROM submitted GROUP BY cid HAVING COUNT(*) > 1)"):
        info = {"error": "DUPLICATE_REQUEST_ID", "row": json.loads(row_json)}
        index.execute("INSERT INTO emissions VALUES (?, ?, ?, ?)", (0, cid, None, json.dumps(info)))
        anomaly_count += 1
    cursor = index.execute("SELECT seq, kind, cid FROM vendor ORDER BY seq")
    resource_count = 0
    for seq, kind, cid in cursor:
        try:
            anomaly_count += _prepare_one_embed_row(index, seq, kind, cid, requests_known)
        except (MemoryError, RecursionError, OverflowError) as exc:
            index.execute("DELETE FROM emissions WHERE seq = ?", (seq,))
            resource_count += 1
            info = {"error": "EMBED_ROW_RESOURCE_FAILURE", "reason": type(exc).__name__}
            index.execute("INSERT INTO emissions VALUES (?, ?, ?, ?)", (seq, cid, None, json.dumps(info)))
    if resource_count:
        reasons.append({"code": "EMBED_ROW_RESOURCE_FAILURE", "count": resource_count})
    if anomaly_count:
        reasons.append({"code": "ANOMALIES", "count": anomaly_count})
    unsupported_counts = _count_embed_unsupported_rows(index, reasons)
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
            "counts": {"anomalies": anomaly_count, "missing": missing,
                       "embed_row_resource_failure": resource_count, **unsupported_counts}}
