"""Persist and serialize home reclaim rename intentions.

The durable journal authorizes recovery of detached candidates after a crash.
Each rename has an intent persisted first, and a partial deletion retains that
intent so recovery can check whether the remaining tree is safe to resume.
"""
from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import os
import time
from pathlib import Path
import uuid

RECLAIM_JOURNAL_FILENAME = ".reclaim-journal.json"
RECLAIM_LOCK_FILENAME = ".reclaim-run.lock"


@contextmanager
def reclaim_run_lock(home: Path, refusal_type):
    """Serialize both planning and deletion, including interrupted-run recovery."""
    lock_path = home / RECLAIM_LOCK_FILENAME
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise refusal_type("another reclaim run is active") from error
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


class ReclaimIntentJournal:
    """Durable rename intentions; filenames alone never confer authority."""

    def __init__(self, home: Path, now: datetime, refusal_type):
        from spendguard.platform.home_reclaim_records import validate_reclaim_intent_entry

        self.home = home
        self.path = home / RECLAIM_JOURNAL_FILENAME
        self.now = now
        self.run_id = uuid.uuid4().hex
        if self.path.is_symlink():
            raise refusal_type("reclaim journal is a symlink")
        try:
            self.entries = json.loads(self.path.read_text()) if self.path.exists() else []
            if not isinstance(self.entries, list):
                raise ValueError("journal is not a list")
            for entry in self.entries:
                validate_reclaim_intent_entry(entry, home)
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise refusal_type(f"could not evaluate reclaim journal: {error}") from error

    def persist(self):
        temporary = self.home / (RECLAIM_JOURNAL_FILENAME + "." + self.run_id)
        with temporary.open("x") as stream:
            json.dump(self.entries, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.path)
        descriptor = os.open(self.home, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def pending_path(self, original: Path) -> Path:
        from spendguard.platform.home_reclaim_references import RECLAIM_PENDING_PREFIX
        return original.with_name(RECLAIM_PENDING_PREFIX + self.run_id + "-" + original.name)

    def original_path(self, pending: Path) -> Path:
        return Path(next(entry["original"] for entry in self.entries if entry["pending"] == str(pending)))

    def contains(self, pending: Path) -> bool:
        return any(entry["pending"] == str(pending) for entry in self.entries)

    def verify_pending(self, pending: Path):
        from spendguard.platform.home_reclaim_allocation_ownership import verify_reclaim_pending_tree
        verify_reclaim_pending_tree(self.entries, pending)

    def verify_registration(self, original: Path, *, allow_dirty=False):
        from spendguard.platform.home_reclaim_references import _reclaim_registered_worktree
        from spendguard.platform.home_reclaim_registration import reclaim_registration_identity
        primary = _reclaim_registered_worktree(original, allow_dirty=allow_dirty)
        return reclaim_registration_identity(original, primary) if primary is not None else None

    def remove_registration(self, identity, original):
        from spendguard.platform.home_reclaim_registration import reclaim_remove_registration
        reclaim_remove_registration(identity, original)

    def record_reclaim_intent(self, original: Path, pending: Path, category=None):
        from spendguard.platform.home_reclaim_capture_gate import reclaim_original_lstat
        from spendguard.platform.home_reclaim_references import RECLAIM_RENAMED
        info = reclaim_original_lstat(original)
        entry = {"original": str(original), "pending": str(pending),
                             "time": self.now.isoformat(), "rename_time_ns": time.time_ns(), "run_id": self.run_id,
                             "device": info.st_dev, "inode": info.st_ino,
                             "birthtime": getattr(info, "st_birthtime", None), "category": category, "state": RECLAIM_RENAMED}
        if category == 'delegate_worktrees':
            entry['registration'] = self.verify_registration(
                original, allow_dirty=getattr(self, 'reclaim_archive', None) is not None)
        from spendguard.platform.home_reclaim_records import reclaim_store_capture_record
        reclaim_store_capture_record(entry, getattr(self, "capture_evidence", None))
        self.entries.append(entry)
        self.persist()

    def set_reclaim_state(self, pending: Path, state: str):
        next(entry for entry in self.entries if entry["pending"] == str(pending))["state"] = state
        self.persist()

    def finish_missing(self):
        from spendguard.platform.home_reclaim_journal_missing import finish_reclaim_missing_entries
        finish_reclaim_missing_entries(self)

    def finish(self, pending: Path):
        self.entries = [entry for entry in self.entries if entry["pending"] != str(pending)]
        self.persist()

    def resolve_pending_registration(self, entry):
        from spendguard.platform.home_reclaim_registration import ReclaimRegistrationChanged
        from spendguard.platform.home_reclaim_records import reclaim_require_confirmation
        reclaim_require_confirmation(entry)
        pending = Path(entry['pending'])
        try:
            self.remove_registration(entry['registration'], Path(entry['original']))
        except ReclaimRegistrationChanged as error:
            self.finish(pending)
            return f'registration left in place: {error}', False
        except (OSError, UnicodeError) as error:
            return f'registration left in place: {error}', False
        self.finish(pending)
        return None, True


def report_unfinished_reclaim_intents(journal, report):
    """Make every remaining intent visible when no earlier report names it."""
    reported = {item['path'] for item in (*report['refusals'], *report['failures'])}
    for entry in journal.entries:
        if entry['original'] not in reported and entry['pending'] not in reported:
            report['failures'].append({'path': entry['pending'], 'reason': 'journaled reclaim remains pending'})




