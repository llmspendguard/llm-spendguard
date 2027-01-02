"""Drive and emit validated embedding batch collections."""

import json
import sqlite3

from .embed_batch_indexing import _index_embed_requests, _index_embed_vendor_file
from .embed_batch_verdict import _prepare_embed_collection


def _decode_embed_emission_group(index, seq, cid):
    """Stage all decoded records for one indexed row before publishing any."""
    rows = index.execute("SELECT vector, info FROM emissions WHERE seq = ? AND cid IS ? ORDER BY rowid", (seq, cid))
    return [(cid, json.loads(vector) if vector is not None else None, json.loads(info)) for vector, info in rows]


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
    """Emit vectors and anomalies, followed by a typed final verdict.

    The verdict states whether missing requests are known; unknown missing
    counts make the verdict incomplete.
    Single-input vectors retain their existing info shape; multi-input vectors
    include the response index in info.
    """
    import spendguard.store.call_corpus as corpus

    client = corpus.resolve__oai_client()
    batch = client.batches.retrieve(batch_id)
    state, terminal, file_ids = _validate_embed_batch_lifecycle(batch, batch_id, corpus)
    notices = corpus.retained_batch_substitutions(batch_id)
    index = None
    try:
        index = sqlite3.connect("")
        index.execute("CREATE TABLE submitted (cid TEXT COLLATE BINARY, count INTEGER, row TEXT)")
        index.execute("CREATE TABLE invalid_requests (row TEXT, error TEXT)")
        index.execute("CREATE TABLE unsupported (cid TEXT COLLATE BINARY, code TEXT)")
        index.execute("CREATE INDEX submitted_cid ON submitted (cid)")
        index.execute("CREATE TABLE vendor (seq INTEGER PRIMARY KEY, kind TEXT, cid TEXT COLLATE BINARY, body TEXT, error TEXT, row TEXT)")
        index.execute("CREATE INDEX vendor_cid ON vendor (cid)")
        index.execute("CREATE TABLE emissions (seq INTEGER, cid TEXT, vector TEXT, info TEXT)")
        index.execute("CREATE INDEX emissions_seq_cid ON emissions (seq, cid)")
        index.execute("CREATE INDEX emissions_cid_seq ON emissions (cid, seq)")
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
        for seq, cid in index.execute("SELECT DISTINCT seq, cid FROM emissions ORDER BY (SELECT MIN(e.seq) FROM emissions e WHERE e.cid IS emissions.cid), seq"):
            try:
                records = _decode_embed_emission_group(index, seq, cid)
            except (MemoryError, RecursionError, OverflowError) as exc:
                code = "EMBED_EMISSION_RESOURCE_FAILURE"
                count = verdict["counts"].get("embed_emission_resource_failure", 0) + 1
                verdict["counts"]["embed_emission_resource_failure"] = count
                verdict["state"] = "INCOMPLETE"
                verdict["reasons"] = [reason for reason in verdict["reasons"] if reason["code"] != code]
                verdict["reasons"].append({"code": code, "count": count})
                records = [(cid, None, {"error": code, "reason": type(exc).__name__})]
            yield from _embed_collected_recovery_details(records, index, notices)
            del records
        if verdict["counts"]["missing"]:
            for (cid,) in index.execute("SELECT cid FROM submitted WHERE cid NOT IN (SELECT cid FROM vendor WHERE cid IS NOT NULL)"):
                yield from _embed_collected_recovery_details([(cid, None, {"error": "MISSING"})], index, notices)
        completed_index, index = index, None
        completed_index.close()
        yield corpus.EmbedCollectionVerdict(verdict)
    except (sqlite3.Error, OSError, ValueError, TypeError, MemoryError, RecursionError, OverflowError) as error:
        yield corpus.EmbedCollectionVerdict({"state": "INCOMPLETE",
                                     "reasons": [{"code": "INDEX_FAILURE", "reason": f"{type(error).__name__}: {error}"}],
                                     "counts": {"anomalies": None, "missing": None}})
    finally:
        if index is not None:
            index.close()


def embed_collection_cli_exit_code(semantic_id, result):
    """Signal an incomplete embedding collection."""
    state = result.get("state") if isinstance(result, dict) else None
    return int(semantic_id == "embed_batch_collect" and state == "INCOMPLETE")


def _embed_collected_recovery_details(records, index, notices):
    """Join emissions to their submitted request before asking for recovery facts.

    Only a unique custom-id join identifies a request. Duplicate ids or an
    unreadable input file cannot establish which model made a vector, so the
    shared recovery authority receives an unknown request in those cases.
    The authority also owns legacy submission reconstruction and missing-model
    observations; embedding collection must not make a second such decision.
    This annotation happens after validation and does not change vector order,
    response indices, resource-failure handling, or the collection verdict.
    """
    from spendguard.store.call_corpus import batch_collection_recovery_facts
    for custom_id, vector, info in records:
        submitted = index.execute("SELECT row FROM submitted WHERE cid=?", (custom_id,)).fetchall()
        request = json.loads(submitted[0][0]) if len(submitted) == 1 else None
        yield custom_id, vector, batch_collection_recovery_facts(info, request, notices)
