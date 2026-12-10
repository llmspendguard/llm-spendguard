"""Index submitted requests and vendor rows for embedding collection."""

import json


def _index_embed_requests(client, batch, index):
    """Read the entire request file; return its availability and any failure."""
    file_id = getattr(batch, "input_file_id", None)
    try:
        if not file_id:
            raise ValueError("vendor input file ID unavailable")
        invalid_count = 0
        with client.files.with_streaming_response.content(file_id) as response:
            for line in response.iter_lines():
                if not line or not str(line).strip():
                    continue
                try:
                    row = json.loads(line)
                    cid = row["custom_id"]
                    value = row["body"]["input"]
                    if not isinstance(cid, str) or not cid:
                        raise ValueError("submitted batch row missing custom_id")
                    count = len(value) if isinstance(value, list) and (not value or not isinstance(value[0], int)) else 1
                    index.execute("INSERT INTO submitted VALUES (?, ?)", (cid, count))
                except (ValueError, TypeError, KeyError) as error:
                    invalid_count += 1
                    index.execute("INSERT INTO invalid_requests VALUES (?, ?)", (str(line), str(error)))
        if invalid_count:
            index.execute("DELETE FROM submitted")
            return f"invalid request rows: {invalid_count}"
        return None
    except Exception as error:
        index.execute("DELETE FROM submitted")
        return f"{type(error).__name__}: {error}"


def _index_embed_vendor_file(client, file_id, kind, index, corpus):
    """Spool each vendor row once, retaining full evidence on disk."""
    if not file_id:
        return None
    failure = None
    for cid, body, error, row in corpus.stream_embed_vendor_safely(client, file_id, corpus):
        if isinstance(error, dict) and error.get("error") == "VENDOR_FILE_INCOMPLETE":
            failure = error.get("reason")
        else:
            index.execute("INSERT INTO vendor (kind, cid, body, error, row) VALUES (?, ?, ?, ?, ?)",
                          (kind, cid, json.dumps(body), json.dumps(error), json.dumps(row)))
    return failure


