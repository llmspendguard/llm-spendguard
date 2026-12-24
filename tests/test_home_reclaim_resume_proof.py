"""Recovery must re-prove a journaled tree before deleting it."""

from contextlib import contextmanager

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-home-reclaim-resume-proof-")

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import os
from unittest.mock import patch

from _filesystem_clock_tick import wait_for_filesystem_clock_past_tree

from spendguard.platform import home_reclaim, home_reclaim_intent_journal
from spendguard.platform.home_reclaim_allocation_ownership import RECLAIM_NANOSECONDS_PER_SECOND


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
        wait_for_filesystem_clock_past_tree(home, original)
        from spendguard.platform.home_reclaim_capture_gate import capture_reclaim_eligibility
        journal.capture_evidence = capture_reclaim_eligibility(original, 'delegate_executions', policy, journal.now, home)
        pending = journal.pending_path(original)
        journal.record_reclaim_intent(original, pending, "delegate_executions")
        original.rename(pending)
        if change == "replace":
            import shutil
            # Allocate the replacement while the journaled tree still exists: a
            # live inode cannot be reassigned, so the replacement's identity
            # differs from the capture on every filesystem, with or without
            # st_birthtime. (rmtree-then-mkdir may reuse the freed inode.)
            staging = home / "replacement"
            staging.mkdir()
            info = staging.lstat()
            journal.entries[0]["device"] = info.st_dev
            journal.entries[0]["inode"] = info.st_ino
            journal.entries[0]["birthtime"] = getattr(info, "st_birthtime", None)
            journal.persist()
            shutil.rmtree(pending)
            staging.rename(pending)
        if change:
            wait_for_filesystem_clock_past_tree(home, pending, journal.path)
            (pending / "new").write_text("new")
            assert (pending / "new").stat().st_ctime_ns > journal.entries[0]["rename_time_ns"]
        accepted = home / "distribution-wheels" / "candidate"
        if independent:
            accepted.parent.mkdir()
            accepted.write_text("reclaimable")
            wait_for_filesystem_clock_past_tree(home, accepted)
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


class ReclaimNoBirthtimeStat:
    """A stat view identical to the filesystem's, minus st_birthtime."""

    def __init__(self, info):
        self._info = info

    def __getattr__(self, name):
        if name in ("st_birthtime", "st_birthtime_ns"):
            raise AttributeError(name)
        return getattr(self._info, name)


@contextmanager
def reclaim_no_birthtime_stats():
    """Force the identity checks down to (device, inode), as on a filesystem without st_birthtime."""
    real_path_lstat = Path.lstat
    real_os_lstat = os.lstat

    def path_lstat(self):
        return ReclaimNoBirthtimeStat(real_path_lstat(self))

    def os_lstat(path, *args, **kwargs):
        return ReclaimNoBirthtimeStat(real_os_lstat(path, *args, **kwargs))

    with patch.object(Path, "lstat", path_lstat), patch("os.lstat", os_lstat):
        yield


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
        wait_for_filesystem_clock_past_tree(home, original)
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
    with reclaim_no_birthtime_stats():
        for change in ("added", "replace"):
            resume_proof_case(change)
    resume_proof_tree_boundaries()
    print("OK test_home_reclaim_resume_proof")


if __name__ == "__main__":
    main()
