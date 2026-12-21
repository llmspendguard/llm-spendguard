"""Interpret embedding results and preserve provider row errors."""

from spendguard.platform import iter_jsonl_records

BATCH_RECOVERY_DIRECTORY_PREFIX = "spendguard-batch-recovery-"
BATCH_RECOVERY_INDEX_FILENAME = "requests.sqlite"
EMBED_COLLECTION_INCOMPLETE_STATE = "INCOMPLETE"


class EmbedCollectionVerdict:
    """Out-of-band final state of a collection stream."""

    def __init__(self, details):
        self.details = details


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
    try:
        if (not isinstance(value, list) or not value or
                any(isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(item)
                    for item in value)):
            return None
    except OverflowError:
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
    """Read submitted IDs incrementally, surfacing IDs absent from both output files.

    Validate the whole input before reporting missing IDs: an invalid later row
    makes the missing count unknown rather than a misleading partial count.
    SQLite retains the identifiers without growing an in-memory request list.
    """
    import json

    input_id = getattr(batch, "input_file_id", None)
    if not input_id:
        raise ValueError("vendor input file ID unavailable")
    seen.execute("CREATE TEMP TABLE submitted (cid TEXT)")
    with client.files.with_streaming_response.content(input_id) as response:
        for line in iter_jsonl_records(response.iter_bytes()):
            if not line or not str(line).strip():
                continue
            row = json.loads(line)
            input_counts["total"] += 1
            cid = row.get("custom_id")
            if not cid:
                raise ValueError("submitted batch row missing custom_id")
            seen.execute("INSERT INTO submitted VALUES (?)", (cid,))
    for (cid,) in seen.execute("SELECT cid FROM submitted WHERE cid NOT IN (SELECT cid FROM seen)"):
        yield cid


def interpret_batch_row_response(row):
    """Preserve conflicting or unsuccessful response evidence before endpoint parsing."""
    response = row.get("response") if isinstance(row.get("response"), dict) else {}
    body = response.get("body") if isinstance(response.get("body"), dict) else {}
    error = row.get("error") or response.get("error") or body.get("error")
    status = response.get("status_code")
    if row.get("response") is not None and row.get("error") is not None:
        return None, {"error": "batch row contains both response and error", "row": row}
    if status != 200:
        return None, {"error": error or f"batch response status {status}", "response": response}
    if error:
        return None, {"error": error.get("message") if isinstance(error, dict) else str(error)}
    return body, None


def stream_embed_reconciliation(client, batch, seen, reconciliation):
    # Read and validate all input records before reporting missing identifiers.
    # A failed or malformed input download cannot establish a missing count;
    # it therefore propagates the actual error to the caller.
    # Provider totals can reveal additional missing requests if their identifiers
    # were omitted from the input file. They cannot identify those requests.
    # These anonymous count discrepancies are separate from input-read failures.
    input_counts = {"total": 0}
    try:
        for cid in stream_missing_embed_ids(client, batch, seen, input_counts):
            reconciliation["missing"] += 1
            yield cid, None, {"error": "MISSING", "state": EMBED_COLLECTION_INCOMPLETE_STATE}
    except Exception:
        reconciliation["missing"] = None
        raise
    else:
        counts = getattr(batch, "request_counts", None)
        total = getattr(counts, "total", None) if counts is not None else None
        if total is not None:
            unidentified = max(0, total - input_counts["total"])
            reconciliation["missing"] += unidentified
            if unidentified:
                yield None, None, {"error": "MISSING", "state": EMBED_COLLECTION_INCOMPLETE_STATE,
                                   "count": unidentified, "ids": "unavailable"}

def stream_embed_vendor_safely(client, file_id, corpus, *, raw_line_observer=None,
                               response_parser=interpret_batch_row_response, row_decoder=None):
    """Stream vendor rows and propagate download failures out of band."""
    from .batch_output_rows import stream_openai_batch_output_rows
    options = {"row_decoder": row_decoder} if row_decoder is not None else {}
    yield from stream_openai_batch_output_rows(client, file_id, response_parser=response_parser,
                                               include_vendor_row=True, raw_line_observer=raw_line_observer, **options)


def summarize_collected_embeddings_stream(destination, rows, partial):
    """Report the published path and the collection verdict."""
    result = {'output_path': str(destination) if destination is not None else None, 'rows': rows, **partial}
    if destination is None:
        result['message'] = 'Collection index failed; no file published.'
        return result
    if partial.get('state') == EMBED_COLLECTION_INCOMPLETE_STATE:
        result['message'] = 'File holds an incomplete collection.'
        import sys
        print(f"Partial batch collection ({partial['state']}) saved to {destination}", file=sys.stderr)
    return result


class EmbedCollectionIndexFailure(RuntimeError):
    """The temporary collection index failed after the verdict was streamed."""


def _serialize_embed_record(record):
    """Encode one complete embedding record as a JSONL line."""
    import json
    custom_id, vector, info = record
    return json.dumps({'custom_id': custom_id, 'vector': vector, 'info': info}) + '\n'


def serialize_collected_embeddings_rows(rows, partial):
    """Serialize embedding IDs and retain output failures in the verdict."""
    from .embed_collection_output import serialize_embed_output_rows
    return serialize_embed_output_rows(rows, partial, _serialize_embed_record,
                                       EmbedCollectionVerdict, EmbedCollectionIndexFailure)


def write_collected_embeddings_jsonl(batch_id, output_path, *, intent, model, capabilities, resolver, capability_id,
                                    partial_name_pattern):
    """Atomically publish streamed JSONL and report counts and any partial lifecycle state."""
    from spendguard.platform import publish_distribution_stream_exclusive
    capability = next(item for item in capabilities if item.semantic_id == capability_id)
    collect = resolver(capability.core_bindings[0].reference)
    partial = {}
    lines = serialize_collected_embeddings_rows(collect(batch_id, intent=intent, model=model),
                                                 partial)
    def handle_embed_stage_failure(custom_id, error, gap_failed=False):
        partial['_output_stage_failed_id'] = custom_id
        from .embed_collection_output import record_embed_output_resource_failure
        return record_embed_output_resource_failure(partial, custom_id, error, 'EMBED_STAGING_RESOURCE_FAILURE',
                                                    _serialize_embed_record, gap_failed=gap_failed)
    destination, rows = publish_distribution_stream_exclusive(
        output_path, lines, partial, partial_name_pattern, on_write_failure=handle_embed_stage_failure)
    return summarize_collected_embeddings_stream(destination, rows, partial)


def index_batch_recovery_requests(client, input_file_id, cleanup):
    """Index the complete input once on scratch disk for bounded-memory recovery."""
    import json
    import sqlite3
    import tempfile
    from spendguard.platform import iter_jsonl_records

    directory = cleanup.enter_context(tempfile.TemporaryDirectory(prefix=BATCH_RECOVERY_DIRECTORY_PREFIX))
    from pathlib import Path
    connection = sqlite3.connect(str(Path(directory) / BATCH_RECOVERY_INDEX_FILENAME))
    cleanup.callback(connection.close)
    connection.execute("CREATE TABLE requests (custom_id TEXT PRIMARY KEY, payload TEXT)")
    try:
        with client.files.with_streaming_response.content(input_file_id) as inputs:
            for input_line in iter_jsonl_records(inputs.iter_bytes()):
                try:
                    request = json.loads(input_line)
                except (TypeError, ValueError):
                    continue
                if isinstance(request, dict) and request.get("custom_id"):
                    connection.execute(
                        "INSERT INTO requests VALUES (?, ?) ON CONFLICT(custom_id) DO UPDATE SET payload=NULL",
                        (request["custom_id"], json.dumps(request)))
        connection.commit()
    except (OSError, ValueError, TypeError) as exc:
        return None, f"batch input could not be read: {exc}"
    return connection, None
