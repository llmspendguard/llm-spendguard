"""Recovery must re-prove a journaled tree before deleting it."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-home-reclaim-resume-proof-")

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import os
import time
from unittest.mock import patch

from spendguard.platform import home_reclaim, home_reclaim_intent_journal
from spendguard.platform.home_reclaim_allocation_ownership import RECLAIM_NANOSECONDS_PER_SECOND


RESUME_CLOCK_POLL_SECONDS = 0.01
RESUME_CLOCK_MARGIN_TICKS = 2


def resume_proof_wait_for_tick(home, reference):
    probe = home / "clock-probe"
    observed = 0
    try:
        while True:
            probe.write_text(str(time.time_ns()))
            timestamp = probe.stat().st_ctime_ns
            if timestamp > reference:
                reference = timestamp
                observed += 1
                if observed == RESUME_CLOCK_MARGIN_TICKS:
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
        (original / "state.json").write_text('{"state": "success"}')
        journal = home_reclaim_intent_journal.ReclaimIntentJournal(home, datetime.now(timezone.utc), home_reclaim.HomeReclaimRefusal)
        policy = home_reclaim._resolved_reclaim_policy(home)
        old = (journal.now - timedelta(days=policy['ephemeral']['delegate_executions']['max_age_days']) - timedelta.resolution).timestamp()
        for item in (*original.iterdir(), original):
            os.utime(item, (old, old))
        # Ensure the filesystem clock advances beyond the last descendant update;
        # equal timestamps cannot prove ordering on coarse-grained filesystems.
        resume_proof_wait_for_tick(home, max(item.lstat().st_ctime_ns for item in original.iterdir()))
        from spendguard.platform.home_reclaim_capture_gate import capture_reclaim_eligibility
        journal.capture_evidence = capture_reclaim_eligibility(original, 'delegate_executions', policy, journal.now, home)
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
            assert (original / "new").exists() and not pending.exists(), (change, report)
            expected = 'different item' if change == 'replace' else 'changed after the eligibility check'
            assert any(expected in item["reason"] for item in report["refusals"]), report
            assert not home_reclaim_intent_journal.ReclaimIntentJournal(home, datetime.now(timezone.utc), home_reclaim.HomeReclaimRefusal).entries
        else:
            assert not pending.exists() and not home_reclaim_intent_journal.ReclaimIntentJournal(home, datetime.now(timezone.utc), home_reclaim.HomeReclaimRefusal).entries, report
        if independent:
            assert not accepted.exists() and report["freed_bytes"] > 0, report


def resume_proof_tree_boundaries():
    from dataclasses import replace
    from spendguard.platform.home_reclaim_capture_gate import capture_reclaim_eligibility, reclaim_capture_tree_changed, verify_reclaim_capture
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        original = home / "unit"
        original.mkdir()
        nested = original / "nested"
        nested.mkdir()
        leaf = nested / "leaf"
        leaf.write_text("data")
        journal = home_reclaim_intent_journal.ReclaimIntentJournal(home, datetime.now(timezone.utc), home_reclaim.HomeReclaimRefusal)
        capture = capture_reclaim_eligibility(original, 'fixture', {'ephemeral': {}}, journal.now)
        pending = journal.pending_path(original)
        journal.record_reclaim_intent(original, pending)
        original.rename(pending)
        journal.verify_pending(pending)
        reference = journal.entries[0]["rename_time_ns"]
        leaf_change = (pending / "nested" / "leaf").lstat().st_ctime_ns
        # The old strict-greater comparison accepted this ambiguous equal tick.
        assert not leaf_change > leaf_change
        assert reclaim_capture_tree_changed(pending, replace(capture, captured_ns=leaf_change))
        assert not reclaim_capture_tree_changed(pending, replace(capture, captured_ns=leaf_change + 1))
        assert verify_reclaim_capture(pending, original, replace(capture, filesystem_clock=False), home,
                                      {'ephemeral': {}}, journal.now, home_reclaim.HomeReclaimRefusal)
        later = reference + RECLAIM_NANOSECONDS_PER_SECOND
        os.utime(pending / "nested" / "leaf", ns=(later, later))
        assert reclaim_capture_tree_changed(pending, capture), "changed nested leaf was accepted"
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
        assert other.entries, "unconfirmed missing intent was discarded"
        other.entries[0]['confirmed'] = True
        other.finish_missing()
        assert not other.entries


def main():
    for change, independent in (("added", False), ("replace", False), (None, False), ("added", True)):
        resume_proof_case(change, independent)
    resume_proof_tree_boundaries()
    print("OK test_home_reclaim_resume_proof")


if __name__ == "__main__":
    main()
