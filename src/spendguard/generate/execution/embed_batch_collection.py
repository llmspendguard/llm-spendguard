"""Drive and emit validated embedding batch collections."""

import json
import sqlite3

from .embed_batch_indexing import _index_embed_requests, _index_embed_vendor_file
from .embed_batch_verdict import _prepare_embed_collection


def _validate_embed_batch_lifecycle(batch, batch_id, corpus):
    """Check lifecycle and endpoint before creating the collection index."""
    state = getattr(batch, "status", None)
    terminal = state in {"failed", "expired", "cancelled"}
    if state != "completed" and not terminal:
        raise corpus.BatchNotFinishedError(batch_id, state)
    endpoint = getattr(batch, "endpoint", None)
    if endpoint != "/v1/embeddings":
        raise ValueError(f"batch {batch_id} has endpoint {endpoint}, not embeddings")
    file_ids = (getattr(batch, "output_file_id", None), getattr(batch, "error_file_id", None))
    if not any(file_ids) and not terminal:
        raise RuntimeError(f"completed batch {batch_id} has no output or error file")
    return state, terminal, file_ids


def stream_embed_batch_collection(batch_id, *, intent, model=None):
    """Emit a verdict followed by vectors and anomalies after indexing every file.

    The verdict marker has error COLLECTION_VERDICT and states whether missing
    requests are known; unknown missing counts make the verdict incomplete.
    Single-input vectors retain their existing info shape; multi-input vectors
    include the response index in info.
    """
    import spendguard.store.call_corpus as corpus

    client = corpus.resolve__oai_client()
    batch = client.batches.retrieve(batch_id)
    state, terminal, file_ids = _validate_embed_batch_lifecycle(batch, batch_id, corpus)
    index = None
    verdict_emitted = False
    try:
        index = sqlite3.connect("")
        index.execute("CREATE TABLE submitted (cid TEXT COLLATE BINARY, count INTEGER, row TEXT)")
        index.execute("CREATE TABLE invalid_requests (row TEXT, error TEXT)")
        index.execute("CREATE INDEX submitted_cid ON submitted (cid)")
        index.execute("CREATE TABLE vendor (seq INTEGER PRIMARY KEY, kind TEXT, cid TEXT COLLATE BINARY, body TEXT, error TEXT, row TEXT)")
        index.execute("CREATE INDEX vendor_cid ON vendor (cid)")
        index.execute("CREATE TABLE emissions (seq INTEGER, cid TEXT, vector TEXT, info TEXT)")
        reasons = []
        request_failure = _index_embed_requests(client, batch, index)
        if request_failure:
            reasons.append({"code": "REQUEST_FILE_UNREADABLE", "reason": request_failure})
        for kind, file_id in zip(("output", "error"), file_ids):
            failure = _index_embed_vendor_file(client, file_id, kind, index, corpus)
            if failure:
                reasons.append({"code": "VENDOR_FILE_UNREADABLE", "file": kind, "reason": failure})
        if terminal:
            reasons.append({"code": "BATCH_TERMINAL", "batch_state": state, "reason": corpus.batch_vendor_errors(batch)})
        verdict = _prepare_embed_collection(index, request_failure is None, reasons, batch)
        verdict_emitted = True
        yield None, None, {"error": "COLLECTION_VERDICT", **verdict}
        for cid, vector_json, info_json in index.execute("SELECT cid, vector, info FROM emissions ORDER BY seq, rowid"):
            yield cid, json.loads(vector_json) if vector_json is not None else None, json.loads(info_json)
        if verdict["counts"]["missing"]:
            for (cid,) in index.execute("SELECT cid FROM submitted WHERE cid NOT IN (SELECT cid FROM vendor WHERE cid IS NOT NULL)"):
                yield cid, None, {"error": "MISSING"}
    except (sqlite3.Error, OSError) as error:
        if verdict_emitted:
            raise corpus.EmbedCollectionIndexFailure(f"INDEX_FAILURE: {type(error).__name__}: {error}") from error
        yield None, None, {"error": "COLLECTION_VERDICT", "state": "INCOMPLETE",
                           "reasons": [{"code": "INDEX_FAILURE", "reason": f"{type(error).__name__}: {error}"}],
                           "counts": {"anomalies": None, "missing": None}}
    finally:
        if index is not None:
            index.close()


def embed_collection_cli_exit_code(semantic_id, result):
    """Signal an incomplete embedding collection."""
    state = result.get("state") if isinstance(result, dict) else None
    return int(semantic_id == "embed_batch_collect" and state == "INCOMPLETE")
