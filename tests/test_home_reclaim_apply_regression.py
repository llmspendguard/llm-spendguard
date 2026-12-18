"""Regression: an unsafe candidate must not suppress other accepted deletions."""
from __future__ import annotations

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-home-reclaim-apply-regression-")

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys
import tempfile
import stat
from unittest.mock import patch

os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from _filesystem_clock_tick import wait_for_filesystem_clock_past_tree

from spendguard.platform import home_reclaim
from spendguard.platform.home_reclaim_allocation_ownership import verify_reclaim_private_roots
from spendguard.platform.home_reclaim_references import ReclaimReferenceUnknown


def reclaim_path_privacy_check():
    with tempfile.TemporaryDirectory() as directory:
        ancestor = Path(directory).resolve()
        home = ancestor / "home"
        delegate = home / "delegate-executions"
        delegate.mkdir(parents=True)
        home.chmod(0o700)
        delegate.chmod(0o755)
        verify_reclaim_private_roots(home)
        home.chmod(0o755)
        verify_reclaim_private_roots(home)
        original_stat = Path.stat

        def traversable_reclaim_stat(path, *args, **kwargs):
            info = original_stat(path, *args, **kwargs)
            values = list(info)
            values[stat.ST_MODE] |= stat.S_IXGRP | stat.S_IXOTH
            return os.stat_result(values)

        with patch.object(Path, "stat", traversable_reclaim_stat):
            try:
                verify_reclaim_private_roots(home)
            except ReclaimReferenceUnknown as error:
                assert "home is accessible to other users" in str(error)
            else:
                raise AssertionError("fully traversable path was accepted")
        def unreadable_reclaim_stat(path, *args, **kwargs):
            if path == ancestor:
                raise PermissionError("ancestor unavailable")
            return original_stat(path, *args, **kwargs)

        with patch.object(Path, "stat", unreadable_reclaim_stat):
            try:
                verify_reclaim_private_roots(home)
            except PermissionError:
                pass
            else:
                raise AssertionError("unreadable ancestor was accepted")


def reclaim_external_link_check():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        home = root / "home"
        home.mkdir()
        target = root / "outside"
        target.mkdir()
        payload = target / "payload"
        payload.write_bytes(b"outside content")
        candidate = home / "distribution-wheels" / "candidate"
        candidate.mkdir(parents=True)
        (candidate / "external-link").symlink_to(target, target_is_directory=True)
        original_lstat = Path.lstat
        scanned = []

        def observe_reclaim_lstat(path, *args, **kwargs):
            if path == target or path.is_relative_to(target):
                scanned.append(path)
            return original_lstat(path, *args, **kwargs)

        wait_for_filesystem_clock_past_tree(home, candidate)
        with patch.object(Path, "lstat", observe_reclaim_lstat), \
             patch("spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths", return_value=set()):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
        assert candidate.exists() and report["refusals"], report
        assert payload.read_bytes() == b"outside content" and not scanned, scanned


def main() -> int:
    reclaim_path_privacy_check()
    reclaim_external_link_check()
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        accepted = home / "distribution-wheels" / "candidate"
        accepted.parent.mkdir()
        accepted.write_bytes(b"wheel")
        refused = home / "delegate-executions" / "owned"
        refused.mkdir(parents=True)
        (refused / "state.json").write_text("{}", encoding="utf-8")
        old = (datetime.now(timezone.utc) - timedelta(days=30)).timestamp()
        os.utime(refused, (old, old))
        wait_for_filesystem_clock_past_tree(home, accepted, refused)
        report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
        assert not accepted.exists(), f"accepted item suppressed by refusal: {report}"
        assert report["freed_bytes"] > 0
    print("OK test_home_reclaim_apply_regression")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
