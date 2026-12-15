"""Recovery must re-prove a journaled tree before deleting it."""
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import os
import time
from unittest.mock import patch

from spendguard.platform import home_reclaim, home_reclaim_intent_journal
from spendguard.platform.home_reclaim_allocation_ownership import RECLAIM_NANOSECONDS_PER_SECOND


RESUME_CLOCK_POLL_SECONDS = 0.01


def resume_proof_wait_for_tick(home, reference):
    probe = home / "clock-probe"
    try:
        while True:
            probe.write_text(str(time.time_ns()))
            if probe.stat().st_ctime_ns > reference:
                break
            time.sleep(RESUME_CLOCK_POLL_SECONDS)
    finally:
        probe.unlink()


def resume_proof_case(change, independent=False):
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        original = home / "delegate-executions" / "job"
        original.mkdir(parents=True)
        (original / "old").write_text("old")
        journal = home_reclaim_intent_journal.ReclaimIntentJournal(home, datetime.now(timezone.utc), home_reclaim.HomeReclaimRefusal)
        pending = journal.pending_path(original)
        journal.record_reclaim_intent(original, pending, "delegate_executions")
        original.rename(pending)
        if change == "replace":
            import shutil
            shutil.rmtree(pending)
            pending.mkdir()
            info = pending.lstat()
            journal.entries[0]["device"] = info.st_dev
            journal.entries[0]["inode"] = info.st_ino
            journal.persist()
        if change:
            resume_proof_wait_for_tick(home, journal.entries[0]["rename_time_ns"])
            (pending / "new").write_text("new")
            assert (pending / "new").stat().st_ctime_ns > journal.entries[0]["rename_time_ns"]
        accepted = home / "lane_queue_archive.jsonl.1"
        if change == "replace" and "rename_time_ns" in journal.entries[0] and hasattr(pending.lstat(), "st_birthtime"):
            earlier = journal.entries[0]["rename_time_ns"] - RECLAIM_NANOSECONDS_PER_SECOND
            for path in (pending, pending / "new"):
                os.utime(path, ns=(earlier, earlier))
        if independent:
            accepted.write_text("reclaimable")
        with patch("spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths", return_value=set()):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
        if change:
            assert (pending / "new").exists(), (change, report)
            if change == "added":
                assert any(str(pending / "new") in item["reason"] for item in report["refusals"]), report
            assert any("pending removal changed since it was journaled" in item["reason"] for item in report["refusals"]), report
            assert report["categories"]["delegate_executions"]["refused_bytes"] > 0, report
            assert home_reclaim_intent_journal.ReclaimIntentJournal(home, datetime.now(timezone.utc), home_reclaim.HomeReclaimRefusal).entries
            with patch("spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths", return_value=set()):
                repeated = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
            assert any(item["path"] == str(pending) for item in repeated["refusals"]), repeated
        else:
            assert not pending.exists() and not home_reclaim_intent_journal.ReclaimIntentJournal(home, datetime.now(timezone.utc), home_reclaim.HomeReclaimRefusal).entries, report
        if independent:
            assert not accepted.exists() and report["freed_bytes"] > 0, report


def resume_proof_tree_boundaries():
    from spendguard.platform.home_reclaim_references import ReclaimReferenceUnknown
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        original = home / "unit"
        original.mkdir()
        nested = original / "nested"
        nested.mkdir()
        leaf = nested / "leaf"
        leaf.write_text("data")
        journal = home_reclaim_intent_journal.ReclaimIntentJournal(home, datetime.now(timezone.utc), home_reclaim.HomeReclaimRefusal)
        pending = journal.pending_path(original)
        journal.record_reclaim_intent(original, pending)
        original.rename(pending)
        journal.verify_pending(pending)
        reference = journal.entries[0]["rename_time_ns"]
        journal.entries[0]["rename_time_ns"] = (pending / "nested" / "leaf").lstat().st_ctime_ns
        try:
            journal.verify_pending(pending)
        except ReclaimReferenceUnknown as error:
            assert str(pending / "nested" / "leaf") in str(error)
        else:
            raise AssertionError("equal descendant change time was accepted")
        journal.entries[0]["rename_time_ns"] = reference
        later = reference + RECLAIM_NANOSECONDS_PER_SECOND
        os.utime(pending / "nested" / "leaf", ns=(later, later))
        try:
            journal.verify_pending(pending)
        except ReclaimReferenceUnknown:
            pass
        else:
            raise AssertionError("changed nested leaf was accepted")
        other = home_reclaim_intent_journal.ReclaimIntentJournal(home, datetime.now(timezone.utc), home_reclaim.HomeReclaimRefusal)
        assert other.pending_path(original) != pending
        real_lstat = os.lstat
        def deny_pending_lstat(path, *args, **kwargs):
            if Path(path) == pending:
                raise PermissionError("unreadable pending path")
            return real_lstat(path, *args, **kwargs)
        with patch("os.lstat", side_effect=deny_pending_lstat):
            other.finish_missing()
        assert other.entries, "unreadable pending path was treated as missing"
        import shutil
        shutil.rmtree(pending)
        other.finish_missing()
        assert not other.entries


def main():
    for change, independent in (("added", False), ("replace", False), (None, False), ("added", True)):
        resume_proof_case(change, independent)
    resume_proof_tree_boundaries()
    print("OK test_home_reclaim_resume_proof")


if __name__ == "__main__":
    main()
