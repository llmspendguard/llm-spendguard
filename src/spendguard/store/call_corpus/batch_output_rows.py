"""Stream OpenAI batch output records for endpoint-specific collectors."""

from spendguard.platform import iter_jsonl_records

import json


def _batch_decode_failure_tuple(exc, line, include_vendor_row):
    """Keep any recovered row alongside the original malformed line."""
    evidence = getattr(exc, "decoded_row", str(line))
    cid = evidence.get("custom_id") if isinstance(evidence, dict) else None
    error = {"error": "unparseable batch output line", "raw": str(line)}
    return (cid, None, error, evidence) if include_vendor_row else (cid, None, error)


def stream_openai_batch_output_rows(client, output_file_id, *, response_parser, include_vendor_row=False,
                                    raw_line_observer=None, row_decoder=json.loads):
    """Stream output JSONL once, preserving the relationship to each request.

    Each yielded tuple contains the custom ID, response body, and error. A bad
    JSON line or missing ID becomes an anomaly with its raw evidence, so callers
    can report it even when no request can be paired. Provider request errors
    retain the ID and message. Successful bodies remain untouched for their
    endpoint-specific consumer (chat text or embedding vector), including usage.
    This reader does not record spend or interpret endpoint-specific values.

    The streaming response stays open only while the iterator is consumed;
    no output file or list of rows is materialized in memory. This matters for
    embedding batches where each row can contain thousands of numeric values.
    Blank lines do not represent requests and are skipped. Errors can occur on
    the row, response, or body; each is reported before endpoint parsing.
    Stream and HTTP failures propagate to the caller; they must not look like
    an exhausted file. The download incurs no inference charge and can be
    repeated safely.
    """
    with client.files.with_streaming_response.content(output_file_id) as resp:
        for line in iter_jsonl_records(resp.iter_bytes()):
            if not line or not str(line).strip():
                continue
            if raw_line_observer is not None:
                raw_line_observer(line)
            try:
                row = row_decoder(line)
            except (ValueError, TypeError, RecursionError, MemoryError) as exc:
                yield _batch_decode_failure_tuple(exc, line, include_vendor_row)
                continue
            if not isinstance(row, dict):
                yield (None, None, {"error": "batch output line is not a JSON object", "raw": str(line)}, row) if include_vendor_row else (None, None, {"error": "batch output line is not a JSON object", "raw": str(line)})
                continue
            cid = row.get("custom_id")
            if not isinstance(cid, str):
                message = "batch output row missing custom_id" if cid is None else "batch output row custom_id must be a string"
                yield (None, None, {"error": message, "raw": str(line)}, row) if include_vendor_row else (None, None, {"error": message, "raw": str(line)})
                continue
            try:
                body, error = response_parser(row)
            except (ValueError, TypeError, OverflowError, RecursionError, MemoryError) as exc:
                body, error = None, {"error": "batch output row interpretation failed", "reason": str(exc)}
            yield (cid, body, error, row) if include_vendor_row else (cid, body, error)
