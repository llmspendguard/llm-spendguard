"""Interpret embedding results and preserve provider row errors."""


def decode_embed_batch_vector(value):
    """Decode SDK native-endian float32 base64, or validate a numeric vector."""
    import array
    import base64
    import binascii
    import math

    if isinstance(value, str):
        try:
            floats = array.array("f")
            floats.frombytes(base64.b64decode(value, validate=True))
            value = floats.tolist()
        except (ValueError, binascii.Error):
            return None
    if (not isinstance(value, list) or not value or
            any(isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(item)
                for item in value)):
        return None
    return value


def interpret_embed_batch_body(body):
    data = body.get("data")
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        return None, {"error": "embedding response must contain exactly one data item", "body": body}
    vector = decode_embed_batch_vector(data[0].get("embedding"))
    if vector is None:
        return None, {"error": "embedding must be a non-empty numeric vector", "body": body}
    return vector, {"usage": body.get("usage") or {}}


def stream_missing_embed_ids(client, batch, seen, input_counts):
    """Read submitted IDs incrementally, surfacing IDs absent from both output files."""
    import json

    input_id = getattr(batch, "input_file_id", None)
    if not input_id:
        return
    with client.files.with_streaming_response.content(input_id) as response:
        for line in response.iter_lines():
            if not line or not str(line).strip():
                continue
            row = json.loads(line)
            input_counts["total"] += 1
            cid = row.get("custom_id")
            if not cid:
                raise ValueError("submitted batch row missing custom_id")
            if not seen.execute("SELECT 1 FROM seen WHERE cid = ?", (cid,)).fetchone():
                yield cid


def interpret_batch_row_response(row):
    """Preserve conflicting or unsuccessful response evidence before endpoint parsing."""
    response = row.get("response") if isinstance(row.get("response"), dict) else {}
    body = response.get("body") if isinstance(response.get("body"), dict) else {}
    error = row.get("error") or response.get("error") or body.get("error")
    status = response.get("status_code")
    if row.get("response") is not None and row.get("error") is not None:
        return None, {"error": "batch row contains both response and error", "row": row}
    if status is not None and status != 200:
        return None, {"error": error or f"batch response status {status}", "response": response}
    if error:
        return None, {"error": error.get("message") if isinstance(error, dict) else str(error)}
    return body, None
