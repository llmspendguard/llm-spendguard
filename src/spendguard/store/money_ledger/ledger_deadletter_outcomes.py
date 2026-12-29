"""Retention decisions and durable outcome evidence for deadletter replay."""

import hashlib
import json
import os
import time
from pathlib import Path
from decimal import Decimal

from .ledger_deadletter_row_shapes import (
    SPEND_DEADLETTER_LEGACY_CHARGE_FIELDS as SPEND_DEADLETTER_LEGACY_CHARGE_FIELDS,
    spend_deadletter_row_shape_reason,
)

LEDGER_DEADLETTER_OUTCOME_SUFFIX = ".outcomes.jsonl"
LEDGER_DEADLETTER_ZERO_USD = Decimal("0")
LEDGER_RETAINED_EVIDENCE_DIGEST_FIELD = "evidence_digest"
LEDGER_OUTCOME_TAIL_CHUNK_BYTES = 4096
LEDGER_DEADLETTER_OUTCOME_PENDING_SUFFIX = ".pending"
LEDGER_DEADLETTER_OUTCOME_ARCHIVE_SUFFIX = ".gz"


def digest_spend_deadletter_retained_evidence(reason, retained_lines):
    """Identify the complete retained evidence and its journaled reason."""
    # The digest covers every byte of every retained line. It is deliberately
    # independent of the outcome journal's length or the number of reasons.
    digest = hashlib.sha256()
    digest.update(json.dumps(reason, sort_keys=True, ensure_ascii=True).encode("ascii"))
    for line in retained_lines:
        digest.update(line.encode("utf-8", errors="surrogateescape"))
    return digest.hexdigest()


def read_spend_deadletter_outcome_tail(outcome_path):
    """Return the entire last line, including its newline if complete."""
    with outcome_path.open("rb") as journal:
        journal.seek(0, os.SEEK_END)
        position = journal.tell()
        pieces = []
        while position:
            size = min(position, LEDGER_OUTCOME_TAIL_CHUNK_BYTES)
            position -= size
            journal.seek(position)
            piece = journal.read(size)
            pieces.append(piece)
            boundary = piece.rfind(b"\n", 0, len(piece) - (1 if len(pieces) == 1 and piece.endswith(b"\n") else 0))
            if boundary >= 0:
                pieces[-1] = piece[boundary + 1:]
                break
        return b"".join(reversed(pieces))


def spend_deadletter_retained_outcome_already_journaled(retry_path, evidence_digest):
    """Trust only a complete, valid final retained record with this digest."""
    # A crash can leave a partial last line. Such a line cannot acknowledge
    # the queue state, even when its visible prefix contains the same digest.
    outcome_path = retry_path.with_name(retry_path.name + LEDGER_DEADLETTER_OUTCOME_SUFFIX)
    try:
        tail = read_spend_deadletter_outcome_tail(outcome_path)
        if not tail.endswith(b"\n"):
            return False
        record = json.loads(tail.decode("utf-8"))
        return (isinstance(record, dict) and record.get("outcome") == "retained"
                and record.get(LEDGER_RETAINED_EVIDENCE_DIGEST_FIELD) == evidence_digest)
    except (OSError, UnicodeError, ValueError):
        return False


def separate_spend_deadletter_partial_outcome(outcome_path):
    """Write without the journal .lock: the sole drain caller holds the spool lock and ledger-writer lease throughout.
    These serialize every journal writer; dependency injection avoids a ledger_writer import edge."""
    try:
        with outcome_path.open("r+b") as journal:
            journal.seek(0, os.SEEK_END)
            if journal.tell():
                journal.seek(-1, os.SEEK_END)
                if journal.read(1) != b"\n":
                    journal.write(b"\n")
                    journal.flush()
                    os.fsync(journal.fileno())
    except FileNotFoundError:
        pass


def journal_changed_spend_deadletter_retention(append_event, retry_path, retained, reason):
    """Journal retained evidence when the latest outcome does not describe it."""
    evidence_digest = digest_spend_deadletter_retained_evidence(reason, retained)
    if not spend_deadletter_retained_outcome_already_journaled(retry_path, evidence_digest):
        persist_spend_deadletter_outcome(append_event, retry_path, "retained", retained, reason,
                                         evidence_digest=evidence_digest)


def spend_deadletter_outcome_reason_counts(record):
    """Read both the counted and legacy single-reason outcome forms."""
    # Earlier journals stored one prose reason. The count is the number of
    # evidence rows in that entry; current journals store a reason histogram.
    counts = record.get("reasons")
    if isinstance(counts, dict):
        return counts
    reason = record.get("reason")
    return {reason: record.get("count", 0)} if reason else {}


def spend_deadletter_outcome_path(retry_path):
    """Name the live outcome journal beside its spool."""
    return retry_path.with_name(retry_path.name + LEDGER_DEADLETTER_OUTCOME_SUFFIX)


def spend_deadletter_review_timestamp_from_line(line, fallback):
    """Return a writer-declared review gap's timestamp, if this line has one."""
    # These keys identify declared diagnostic records, not guessed intent.
    # An undecodable line remains in the queue but has no declared class.
    try:
        payload = json.loads(line)
    except (ValueError, UnicodeError):
        return None
    if not isinstance(payload, dict) or not (payload.get("realtime_log_gap") or payload.get("batch_calls_gap")):
        return None
    recorded = payload.get("spooled_at")
    return (recorded, False) if isinstance(recorded, (int, float)) else (fallback, True)


def iter_spend_deadletter_review_timestamps(retry_path):
    """Yield the time and provenance of every writer-declared review gap."""
    retry_path = Path(retry_path)
    if not retry_path.exists():
        return
    # Older gap records had no insertion time. Their spool mtime is a lower
    # bound on age; the marker keeps that limitation visible to the caller.
    # The scan streams lines so health memory does not grow with the queue.
    fallback = retry_path.stat().st_mtime
    with retry_path.open(encoding="utf-8", errors="surrogateescape") as spool:
        for line in spool:
            timestamp = spend_deadletter_review_timestamp_from_line(line, fallback)
            if timestamp is not None:
                yield timestamp


def spend_deadletter_review_health(retry_paths):
    """Count known human-review row classes without changing retry evidence."""
    # The oldest age is computed from all diagnostic rows across all tiers.
    # A missing timestamp is reported as an estimate, not silently asserted.
    now = time.time()
    count = 0
    oldest = None
    estimated = False
    for retry_path in retry_paths:
        for recorded, lower_bound in iter_spend_deadletter_review_timestamps(retry_path):
            count += 1
            estimated |= lower_bound
            oldest = recorded if oldest is None else min(oldest, recorded)
    return {"count": count, "oldest_age_s": max(0.0, now - oldest) if oldest is not None else 0.0,
            "age_is_lower_bound": estimated}


def rotate_spend_deadletter_outcome_if_full(retry_path, max_bytes):
    """Stop live appends at a segment boundary while holding the spool lock."""
    # The spool lock is also the journal writer's exclusion lock. Rename and
    # directory sync make the closed segment discoverable after a crash.
    from spendguard.store.configuration import sync_published_directory
    from .ledger_writer import locked_spend_deadletter_path
    outcome_path = spend_deadletter_outcome_path(retry_path)
    pending_path = outcome_path.with_name(outcome_path.name + LEDGER_DEADLETTER_OUTCOME_PENDING_SUFFIX)
    with locked_spend_deadletter_path(retry_path):
        if not pending_path.exists() and outcome_path.exists() and outcome_path.stat().st_size >= max_bytes:
            os.replace(outcome_path, pending_path)
            sync_published_directory(outcome_path.parent)
    return pending_path


def archive_spend_deadletter_pending_outcome(retry_path, pending_path):
    """Verify a closed segment before removing its original, including on retry."""
    # Compression runs after the rename, in the existing background owner.
    # It never allocates a buffer proportional to the journal's size.
    from spendguard.store.configuration import publish_verified_gzip_segment, sync_published_directory
    from .ledger_writer import locked_spend_deadletter_path
    if not pending_path.exists():
        return
    # The pending file survives a crash at every point below. The destination
    # is content-addressed and the shared publisher checks any existing copy.
    with pending_path.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    outcome_path = spend_deadletter_outcome_path(retry_path)
    destination = outcome_path.with_name(outcome_path.name + "." + digest + LEDGER_DEADLETTER_OUTCOME_ARCHIVE_SUFFIX)
    publish_verified_gzip_segment(destination, source=pending_path)
    with locked_spend_deadletter_path(retry_path):
        # Read the original again after publication. Only identical evidence
        # may be unlinked; the archive publisher read back the gzip already.
        with pending_path.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != digest:
                raise OSError("outcome pending segment changed during compression")
        pending_path.unlink()
        sync_published_directory(outcome_path.parent)


def maintain_spend_deadletter_outcomes(retry_paths, max_bytes):
    """Rotate in the background under spool exclusion and verify a streamed archive."""
    # Retry an earlier pending segment before rotating another live journal.
    # A fresh live journal may coexist with the pending one during recovery.
    if max_bytes <= 0:
        raise ValueError("ledger.deadletter_outcome_max_bytes must be positive")
    for retry_path in retry_paths:
        retry_path = Path(retry_path)
        pending_path = rotate_spend_deadletter_outcome_if_full(retry_path, max_bytes)
        archive_spend_deadletter_pending_outcome(retry_path, pending_path)


def replace_changed_spend_deadletter_spool(replace_spool, retry_path, retained, original_lines):
    """Publish only when the staged spool differs from the locked original."""
    if retained != original_lines:
        replace_spool(retry_path, retained)


def spend_deadletter_retention_reason(payload, retry_limit):
    """Name rows this reader will not replay; None means the row is replayable."""
    shape_reason = spend_deadletter_row_shape_reason(payload)
    if shape_reason:
        return shape_reason
    try:
        attempts = int(payload.get("retry_attempts", 0))
    except (TypeError, ValueError, OverflowError):
        return "invalid retry_attempts in spool row"
    if attempts >= retry_limit:
        return "retry limit exhausted; evidence retained"
    return None


def summarize_spend_deadletter_outcome_amounts(evidence):
    """Account for both spend axes without assuming every retained row has money."""
    # Diagnostic and undecodable rows have no trustworthy dollar value. Count
    # those rows explicitly rather than treating an absent amount as zero.
    billed_usd = LEDGER_DEADLETTER_ZERO_USD
    est_sub_value_usd = LEDGER_DEADLETTER_ZERO_USD
    unknown_amount_count = 0
    for item in evidence:
        try:
            payload = json.loads(item) if isinstance(item, str) else item
            event = payload.get("event", payload)
            amount = Decimal(str(event.get("usd", payload.get("cost"))))
            if event.get("billed", 1):
                billed_usd += amount
            else:
                est_sub_value_usd += amount
        except (ValueError, TypeError, AttributeError, ArithmeticError):
            unknown_amount_count += 1
    return billed_usd, est_sub_value_usd, unknown_amount_count


def persist_spend_deadletter_outcome(append_spend_deadletter_event, retry_path, outcome, evidence, reason, *, evidence_digest=None):
    """Fsync a separate recovery history before the corresponding spool shrinks."""
    # Recovery entries describe only the committed rows in this pass. Retained
    # entries describe the current complete queue using bounded reason counts.
    # This keeps one journal line proportional to a change, not queue length.
    billed_usd, est_sub_value_usd, unknown_amount_count = summarize_spend_deadletter_outcome_amounts(evidence)
    outcome_path = spend_deadletter_outcome_path(retry_path)
    # This outcome timestamp is persisted.
    record = {
        "outcome": outcome, "count": len(evidence), "billed_usd": str(billed_usd),
        "est_sub_value_usd": str(est_sub_value_usd), "unknown_amount_count": unknown_amount_count,
        "reason": "retained evidence; see reasons" if isinstance(reason, dict) else reason,
        "recorded_at": time.time(), "spool_path": str(retry_path),
    }
    if isinstance(reason, dict):
        record["reasons"] = reason
    if evidence_digest is not None:
        record[LEDGER_RETAINED_EVIDENCE_DIGEST_FIELD] = evidence_digest
    separate_spend_deadletter_partial_outcome(outcome_path)
    append_spend_deadletter_event(outcome_path, record)
    directory_fd = os.open(outcome_path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
