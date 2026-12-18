"""Retention decisions and durable outcome evidence for deadletter replay."""

import hashlib
import json
import os
import time
from decimal import Decimal

from .ledger_deadletter_row_shapes import (
    SPEND_DEADLETTER_LEGACY_CHARGE_FIELDS as SPEND_DEADLETTER_LEGACY_CHARGE_FIELDS,
    spend_deadletter_row_shape_reason,
)

LEDGER_DEADLETTER_OUTCOME_SUFFIX = ".outcomes.jsonl"
LEDGER_DEADLETTER_ZERO_USD = Decimal("0")
LEDGER_RETAINED_EVIDENCE_DIGEST_FIELD = "evidence_digest"
LEDGER_OUTCOME_TAIL_CHUNK_BYTES = 4096


def digest_spend_deadletter_retained_evidence(reason, retained_lines):
    """Identify the complete retained evidence and its journaled reason."""
    canonical = json.dumps([reason, retained_lines], ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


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

def persist_spend_deadletter_outcome(append_spend_deadletter_event, retry_path, outcome, evidence, reason, *, evidence_digest=None):
    """Fsync a separate recovery history before the corresponding spool shrinks."""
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
    outcome_path = retry_path.with_name(retry_path.name + LEDGER_DEADLETTER_OUTCOME_SUFFIX)
    # This outcome timestamp is persisted.
    record = {
        "outcome": outcome, "count": len(evidence), "billed_usd": str(billed_usd),
        "est_sub_value_usd": str(est_sub_value_usd), "unknown_amount_count": unknown_amount_count,
        "reason": reason, "recorded_at": time.time(), "spool_path": str(retry_path),
    }
    if evidence_digest is not None:
        record[LEDGER_RETAINED_EVIDENCE_DIGEST_FIELD] = evidence_digest
    separate_spend_deadletter_partial_outcome(outcome_path)
    append_spend_deadletter_event(outcome_path, record)
    directory_fd = os.open(outcome_path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
