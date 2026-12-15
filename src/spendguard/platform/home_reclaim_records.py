"""Records and validation shared by reclamation layers."""
from dataclasses import asdict
from pathlib import Path

from spendguard.platform.home_reclaim_references import RECLAIM_PENDING_PREFIX, ReclaimReferenceUnknown

def validate_reclaim_intent_entry(entry, home):
    original, pending = Path(entry["original"]), Path(entry["pending"])
    if (not original.is_absolute() or not pending.is_absolute()
            or original.parent != pending.parent or not original.is_relative_to(home)
            or pending.name not in (RECLAIM_PENDING_PREFIX + original.name,
                                    RECLAIM_PENDING_PREFIX + entry["run_id"] + "-" + original.name)
            or not isinstance(entry["device"], int) or not isinstance(entry["inode"], int)
            or entry.get("state", "RENAMED") not in ("RENAMED", "REMOVING", "RESTORE-BLOCKED", "REGISTRATION-PENDING")
            or not entry["time"] or not entry["run_id"]):
        raise ValueError("invalid journal entry")


def reclaim_store_capture_record(entry, capture):
    """Save the evidence that must survive a crash before verification."""
    entry['capture'] = asdict(capture) if capture is not None else None


def reclaim_require_confirmation(entry):
    """Refuse any removal or registration cleanup without a durable mark."""
    if not isinstance(entry, dict) or entry.get('confirmed') is not True:
        raise ReclaimReferenceUnknown('could not evaluate: reclaim entry is not confirmed')

