"""Durable batch submission intent and recovery by request content."""
import hashlib
import json
import os
import time
import uuid

from ...store import configuration

SUBMISSION_DIGEST_METADATA_KEY = "spendguard_jsonl_sha256"
SUBMISSION_INTENT_METADATA_KEY = "spendguard_submission_intent"
SUBMISSION_DIGEST_READ_BYTES = 1024 * 1024
SUBMISSION_AUDIT_SUFFIX = ".gate.json"
SUBMISSION_PATH_HASH_LENGTH = 8


def submission_content_digest(jsonl_path):
    """Hash the complete request file without buffering it."""
    digest = hashlib.sha256()
    with open(jsonl_path, "rb") as request_file:
        for chunk in iter(lambda: request_file.read(SUBMISSION_DIGEST_READ_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def submission_audit_path(jsonl_path, audit_dir):
    path_hash = hashlib.sha256(os.path.abspath(jsonl_path).encode()).hexdigest()[:SUBMISSION_PATH_HASH_LENGTH]
    return os.path.join(audit_dir, f"{os.path.basename(jsonl_path)}.{path_hash}{SUBMISSION_AUDIT_SUFFIX}")


def prepare_submission_audit(jsonl_path, audit_dir, estimate, cap_dollars, expected_cost, metadata):
    """Write the estimate and content identity before any submission."""
    os.makedirs(audit_dir, exist_ok=True)
    record = {**estimate, "jsonl": jsonl_path, "cap": cap_dollars, "expected": expected_cost,
              "content_sha256": submission_content_digest(jsonl_path)}
    batch_metadata = dict(metadata or {})
    if (SUBMISSION_DIGEST_METADATA_KEY in batch_metadata
            and batch_metadata[SUBMISSION_DIGEST_METADATA_KEY] != record["content_sha256"]):
        raise ValueError("submission digest metadata conflicts with request file")
    batch_metadata[SUBMISSION_DIGEST_METADATA_KEY] = record["content_sha256"]
    audit_path = submission_audit_path(jsonl_path, audit_dir)
    def preserve_prior_submissions(previous):
        history = list(previous.get("previous_submissions", []))
        if previous.get("intent_at") or previous.get("batch_id"):
            history.append({key: value for key, value in previous.items() if key != "previous_submissions"})
        record["previous_submissions"] = history
        return record
    configuration.update_json(audit_path, preserve_prior_submissions, quarantine_unparseable=True)
    return record, batch_metadata, audit_path


def record_submission_intent(audit_path, record, batch_metadata):
    """Persist the time of the pending create before requesting it from the vendor."""
    if SUBMISSION_INTENT_METADATA_KEY in batch_metadata:
        raise ValueError("submission intent metadata is reserved")
    record["intent_id"] = uuid.uuid4().hex
    batch_metadata[SUBMISSION_INTENT_METADATA_KEY] = record["intent_id"]
    record["intent_at"] = time.time()
    configuration.update_json(audit_path, lambda _d: record, quarantine_unparseable=True)


def record_submission_completion(audit_path, record, batch_id):
    record.update(batch_id=batch_id, submitted_at=time.time())
    configuration.update_json(audit_path, lambda _d: record, quarantine_unparseable=True)


def lookup_submission_recovery(jsonl_path=None, *, digest=None, client=None, audit_dir=None):
    """Prefer a durable local batch ID; consult provider listing for an unresolved intent."""
    if (jsonl_path is None) == (digest is None):
        raise ValueError("provide exactly one of jsonl_path or digest")
    digest = digest if digest is not None else submission_content_digest(jsonl_path)
    audit_dir = audit_dir if audit_dir is not None else str(configuration.active_spendguard_home())
    paths = ([submission_audit_path(jsonl_path, audit_dir)] if jsonl_path is not None else
             [entry.path for entry in os.scandir(audit_dir) if entry.name.endswith(SUBMISSION_AUDIT_SUFFIX)]
             if os.path.isdir(audit_dir) else [])
    records = []
    for path in paths:
        try:
            with open(path) as handle:
                record = json.load(handle)
        except FileNotFoundError:
            continue
        for candidate in [*record.get("previous_submissions", []), record]:
            if candidate.get("content_sha256") == digest and (candidate.get("intent_at") or candidate.get("batch_id")):
                records.append(candidate)
    if records:
        latest = max(records, key=lambda record: record.get("intent_at", record.get("submitted_at", 0)))
        if latest.get("batch_id"):
            return latest["batch_id"]
    from spendguard.store import call_corpus
    metadata_key = SUBMISSION_INTENT_METADATA_KEY if records and latest.get("intent_id") else SUBMISSION_DIGEST_METADATA_KEY
    metadata_value = latest["intent_id"] if metadata_key == SUBMISSION_INTENT_METADATA_KEY else digest
    return call_corpus.resolve_find_live_batch_by_metadata(metadata_key, metadata_value, client=client)
