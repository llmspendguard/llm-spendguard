"""Index submitted requests and vendor rows for embedding collection."""

from spendguard.platform import iter_jsonl_records

import json
import sqlite3

from .embed_batch_row_validation import classify_embed_request_support, interpret_embed_vendor_schema, parse_embed_batch_json


def _write_embed_collection_index(index, statement, values):
    """Keep filesystem errors from index writes distinct from download failures."""
    try:
        index.execute(statement, values)
    except OSError as error:
        raise sqlite3.OperationalError(f"index write failed: {error}") from error


def _record_invalid_embed_request(index, row, line, error):
    """Retain the raw line if the decoded request cannot be serialized."""
    try:
        evidence_json = json.dumps(row)
    except (ValueError, TypeError, OverflowError, RecursionError, MemoryError):
        evidence_json = json.dumps(str(line))
    _write_embed_collection_index(index, "INSERT INTO invalid_requests VALUES (?, ?)",
                                  (evidence_json, str(error)))


def _index_embed_requests(client, batch, index):
    """Read the entire request file and preserve malformed request evidence."""
    file_id = getattr(batch, "input_file_id", None)
    invalid_count = 0
    try:
        if not file_id:
            raise ValueError("vendor input file ID unavailable")
        with client.files.with_streaming_response.content(file_id) as response:
            for line in iter_jsonl_records(response.iter_bytes()):
                if not line or not str(line).strip():
                    continue
                row = str(line)
                try:
                    row = parse_embed_batch_json(line)
                    token_input, unsupported_encoding = classify_embed_request_support(row)
                    cid = row["custom_id"]
                    value = row["body"]["input"]
                    count = len(value) if isinstance(value, list) else 1
                    _write_embed_collection_index(index, "INSERT INTO submitted VALUES (?, ?, ?)",
                                                  (cid, count, json.dumps(row)))
                    for enabled, code in ((token_input, "UNSUPPORTED_INPUT_TOKEN_ARRAYS"),
                                          (unsupported_encoding, "UNSUPPORTED_VECTOR_ENCODING")):
                        if enabled:
                            _write_embed_collection_index(index, "INSERT INTO unsupported VALUES (?, ?)", (cid, code))
                except (ValueError, TypeError, KeyError, OverflowError, RecursionError, MemoryError) as error:
                    invalid_count += 1
                    _record_invalid_embed_request(index, row, line, error)
        return f"invalid request rows: {invalid_count}" if invalid_count else None
    except sqlite3.Error:
        raise
    except Exception as error:
        return f"{type(error).__name__}: {error}"


def _index_embed_vendor_file(client, file_id, kind, index, corpus):
    """Spool each vendor row once; download failures are out of band."""
    if not file_id:
        return None
    raw_line = [None]
    try:
        for cid, body, error, row in corpus.stream_embed_vendor_safely(
                client, file_id, corpus, raw_line_observer=lambda line: raw_line.__setitem__(0, line),
                row_decoder=parse_embed_batch_json, response_parser=lambda row: interpret_embed_vendor_schema(row, kind)):
            try:
                encoded = json.dumps(body), json.dumps(error), json.dumps(row)
            except (ValueError, TypeError, OverflowError, RecursionError, MemoryError) as exc:
                cid = None
                encoded = (json.dumps(None), json.dumps({"error": "ROW_SERIALIZATION_FAILURE",
                           "reason": f"{type(exc).__name__}: {exc}"}), json.dumps(str(raw_line[0])))
            _write_embed_collection_index(index,
                "INSERT INTO vendor (kind, cid, body, error, row) VALUES (?, ?, ?, ?, ?)",
                (kind, cid, *encoded))
    except sqlite3.Error:
        raise
    except Exception as error:
        return f"{type(error).__name__}: {error}"
    return None
