"""Retention decisions and durable outcome evidence for deadletter replay."""

import json
import os
import time
from decimal import Decimal

LEDGER_DEADLETTER_OUTCOME_SUFFIX = ".outcomes.jsonl"
LEDGER_DEADLETTER_ZERO_USD = Decimal("0")


def spend_deadletter_retention_reason(payload, retry_limit):
    if payload.get("realtime_log_gap") or payload.get("billed_violation_delivery_failure"):
        return ("billed violation delivery failure requires review",
                "realtime log capture gap requires review")[bool(payload.get("realtime_log_gap"))]
    if int(payload.get("retry_attempts", 0)) >= retry_limit:
        return "retry limit exhausted; evidence retained"
    return None

def persist_spend_deadletter_outcome(append_spend_deadletter_event, retry_path, outcome, evidence, reason):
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
    append_spend_deadletter_event(outcome_path, {
        "outcome": outcome, "count": len(evidence), "billed_usd": str(billed_usd),
        "est_sub_value_usd": str(est_sub_value_usd), "unknown_amount_count": unknown_amount_count,
        "reason": reason, "recorded_at": time.time(), "spool_path": str(retry_path),
    })
    directory_fd = os.open(outcome_path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
