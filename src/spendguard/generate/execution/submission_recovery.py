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
SUBMISSION_EMPTY_TERMINAL_STATES = frozenset({"failed", "expired", "cancelled"})


def submission_content_digest(jsonl_path):
    """Hash the complete request file without buffering it."""
    digest = hashlib.sha256()
    with open(jsonl_path, "rb") as request_file:
        for chunk in iter(lambda: request_file.read(SUBMISSION_DIGEST_READ_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def submission_audit_path(digest, audit_dir):
    return os.path.join(audit_dir, digest + SUBMISSION_AUDIT_SUFFIX)


def prepare_submission_audit(jsonl_path, audit_dir, estimate, cap_dollars, expected_cost, metadata,
                             *, intent=None, allow_duplicate_submission=False, content_digest=None):
    """Atomically reserve this content before upload; concurrent creates cannot both pass."""
    os.makedirs(audit_dir, exist_ok=True)
    digest = content_digest if content_digest is not None else submission_content_digest(jsonl_path)
    submission_id = uuid.uuid4().hex
    record = {**estimate, "jsonl": os.path.abspath(jsonl_path), "cap": cap_dollars, "expected": expected_cost,
              "content_sha256": digest, "submission_id": submission_id, "intent_id": submission_id,
              "intent": intent, "intent_at": time.time(), "state": "unresolved",
              "owner_pid": os.getpid(), "batch_create_started": False}
    batch_metadata = dict(metadata or {})
    if SUBMISSION_INTENT_METADATA_KEY in batch_metadata:
        raise ValueError("submission intent metadata is reserved")
    if (SUBMISSION_DIGEST_METADATA_KEY in batch_metadata
            and batch_metadata[SUBMISSION_DIGEST_METADATA_KEY] != digest):
        raise ValueError("submission digest metadata conflicts with request file")
    batch_metadata.update({SUBMISSION_DIGEST_METADATA_KEY: digest, SUBMISSION_INTENT_METADATA_KEY: submission_id})
    audit_path = submission_audit_path(digest, audit_dir)

    def reserve_submission(previous):
        submissions = previous.setdefault("submissions", {})
        existing_records = list(submissions.values())
        for entry in os.scandir(audit_dir):
            if entry.path == audit_path or not entry.name.endswith(SUBMISSION_AUDIT_SUFFIX):
                continue
            with open(entry.path) as handle:
                legacy = json.load(handle)
            for candidate in [*legacy.get("previous_submissions", []), legacy]:
                if candidate.get("content_sha256") == digest and (candidate.get("intent_at") or candidate.get("batch_id")):
                    existing_records.append(candidate)
        if existing_records and not allow_duplicate_submission:
            existing_records = [entry for entry in existing_records if submission_entry_blocks_retry(entry)]
        if existing_records and not allow_duplicate_submission:
            existing = max(existing_records, key=lambda entry: entry.get("intent_at", 0))
            existing_id = existing.get("submission_id") or existing.get("intent_id") or existing.get("batch_id")
            state = existing.get("state") or ("accepted" if existing.get("batch_id") else "unresolved")
            raise RuntimeError(f"REFUSED duplicate submission {existing_id} state={state}; "
                               "pass allow_duplicate_submission=True to override")
        submissions[submission_id] = record
        return previous

    from spendguard.store.money_ledger import locked_spend_deadletter_path
    with locked_spend_deadletter_path(audit_path):
        configuration.update_json(audit_path, reserve_submission, required=True, keep_backups=0)
    return record, batch_metadata, audit_path


def submission_entry_blocks_retry(entry):
    """Ask the vendor before releasing a known batch; unavailable state stays blocked."""
    if entry.get("state") == "proved_not_submitted":
        return False
    batch_id = entry.get("batch_id")
    if not batch_id:
        return True
    try:
        from openai import OpenAI
        batch = OpenAI(api_key=configuration.api_key("OPENAI_API_KEY")).batches.retrieve(batch_id)
        counts = getattr(batch, "request_counts", None)
        return not (batch.status in SUBMISSION_EMPTY_TERMINAL_STATES
                    and counts is not None and counts.completed == 0
                    and not getattr(batch, "output_file_id", None)
                    and not getattr(batch, "error_file_id", None))
    except Exception as exc:
        raise RuntimeError(f"REFUSED duplicate submission {batch_id}: cannot verify vendor state: {exc}") from exc



def release_submission_before_create(audit_path, record):
    """Release a reservation after this owner failed before batch creation began."""
    def release_unstarted(previous):
        entry = previous["submissions"][record["submission_id"]]
        if entry.get("batch_create_started") is not False:
            raise RuntimeError("cannot release a reservation after batch create began")
        entry.update(state="proved_not_submitted", resolution_proof="owner confirms batch create never began")
        return previous
    from spendguard.store.money_ledger import locked_spend_deadletter_path
    with locked_spend_deadletter_path(audit_path):
        configuration.update_json(audit_path, release_unstarted, required=True, keep_backups=0)

def mark_submission_create_started(audit_path, record):
    """Durably mark the point after which batch acceptance may be ambiguous."""
    def mark_create(previous):
        previous["submissions"][record["submission_id"]]["batch_create_started"] = True
        return previous
    from spendguard.store.money_ledger import locked_spend_deadletter_path
    with locked_spend_deadletter_path(audit_path):
        configuration.update_json(audit_path, mark_create, required=True, keep_backups=0)


def resolve_abandoned_submission(audit_path, submission_id, *, client):
    """Clear a dead owner's reservation only after proving batch create never began.

    Call explicitly with the audit path, submission ID, and an authenticated vendor
    client. The returned proof names the owner and confirms no matching vendor batch.
    Old records or records whose create began cannot be resolved by this method.
    """
    from spendguard.store.money_ledger import locked_spend_deadletter_path
    from spendguard.store import call_corpus
    with locked_spend_deadletter_path(audit_path):
        with open(audit_path) as handle:
            record = json.load(handle)["submissions"][submission_id]
        if record.get("batch_create_started") is not False or not record.get("owner_pid"):
            raise RuntimeError("cannot prove batch create did not begin")
        try:
            os.kill(record["owner_pid"], 0)
        except ProcessLookupError:
            pass
        else:
            raise RuntimeError("reservation owner is still alive")
        if call_corpus.resolve_find_live_batch_by_metadata(SUBMISSION_INTENT_METADATA_KEY, submission_id, client=client, require_complete=True):
            raise RuntimeError("vendor batch exists for reservation; recover it instead")
        proof = f"owner {record['owner_pid']} is gone; batch create never began; vendor has no matching batch"
        def clear_abandoned(previous):
            previous["submissions"][submission_id].update(state="proved_not_submitted", resolution_proof=proof)
            return previous
        configuration.update_json(audit_path, clear_abandoned, required=True, keep_backups=0)
    return proof


def record_submission_completion(audit_path, record, batch_id):
    """Persist acceptance independently of any other submission of the same content."""
    def complete_submission(previous):
        entry = previous["submissions"][record["submission_id"]]
        entry.update(batch_id=batch_id, submitted_at=time.time(), state="accepted")
        return previous
    from spendguard.store.money_ledger import locked_spend_deadletter_path
    with locked_spend_deadletter_path(audit_path):
        configuration.update_json(audit_path, complete_submission, required=True, keep_backups=0)


def recover_submission_entry(entry, document, path, client):
    """Resolve acceptance using the unique reservation and book under the provider's batch ID.

    The metadata is attached before create. It therefore closes the window in which
    the provider accepted the batch but the local process died before saving its ID.
    The ledger owns deduplication so a crash after booking is safe to retry too.
    Legacy records have no stable booking key, so their accounting needs reconciliation.
    """
    entry = dict(entry)
    entry.setdefault("submission_id", entry.get("intent_id"))
    entry.setdefault("state", "accepted" if entry.get("batch_id") else "unresolved")
    if not entry.get("batch_id") and entry.get("intent_id"):
        from spendguard.store import call_corpus
        batch_id = call_corpus.resolve_find_live_batch_by_metadata(
            SUBMISSION_INTENT_METADATA_KEY, entry["intent_id"], client=client, require_complete=True)
        if batch_id:
            entry.update(batch_id=batch_id, state="accepted")
            if "submissions" in document:
                record_submission_completion(path, entry, batch_id)
    if entry.get("batch_id") and "submissions" not in document:
        entry["booking_state"] = "unknown_legacy_reconcile_required"
    elif entry.get("batch_id"):
        from spendguard.manage import admission
        admission.resolve_record_accepted_batch_estimate(
            {**entry, "provider": "openai"}, batch_id=entry["batch_id"], intent=entry.get("intent"),
            record_call_context=False)
    return entry


def lookup_all_submission_recovery(jsonl_path=None, *, digest=None, client=None, audit_dir=None):
    """Return all matching submissions newest first, resolving and booking accepted ones."""
    if (jsonl_path is None) == (digest is None):
        raise ValueError("provide exactly one of jsonl_path or digest")
    digest = digest if digest is not None else submission_content_digest(jsonl_path)
    audit_dir = audit_dir if audit_dir is not None else str(configuration.active_spendguard_home())
    paths = [entry.path for entry in os.scandir(audit_dir) if entry.name.endswith(SUBMISSION_AUDIT_SUFFIX)] if os.path.isdir(audit_dir) else []
    records = []
    for path in paths:
        try:
            with open(path) as handle:
                document = json.load(handle)
        except FileNotFoundError:
            continue
        candidates = list(document.get("submissions", {}).values())
        candidates += [*document.get("previous_submissions", []), document]
        for entry in candidates:
            if entry.get("content_sha256") != digest or not (entry.get("intent_at") or entry.get("batch_id")):
                continue
            records.append(recover_submission_entry(entry, document, path, client))
    return sorted(records, key=lambda entry: entry.get("intent_at", entry.get("submitted_at", 0)), reverse=True)


def lookup_submission_recovery(jsonl_path=None, *, digest=None, client=None, audit_dir=None):
    """Return a unique batch ID; refuse ambiguity instead of hiding paid submissions."""
    records = lookup_all_submission_recovery(jsonl_path, digest=digest, client=client, audit_dir=audit_dir)
    if len(records) > 1:
        raise RuntimeError("ambiguous submission recovery: " + ", ".join(
            f"{entry.get('submission_id')} state={entry['state']}" for entry in records))
    if records and records[0].get("booking_state") == "unknown_legacy_reconcile_required":
        raise RuntimeError("legacy booking is unknown; reconcile before recovery: "
                           f"{records[0].get('submission_id')} batch={records[0]['batch_id']}")
    return records[0].get("batch_id") if records else None
