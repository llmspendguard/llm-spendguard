"""Safety proofs for delegate ownership and process-held descendants."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-home-reclaim-reference-regressions-")

from datetime import datetime, timedelta, timezone
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="reclaim-reference-home-")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from _filesystem_clock_tick import wait_for_filesystem_clock_past_tree

from spendguard.platform import home_reclaim_allocation_ownership
from spendguard.platform import home_reclaim, home_reclaim_processing, home_reclaim_references as refs
from spendguard.platform.home_reclaim_intent_journal import ReclaimIntentJournal
from spendguard.platform.home_reclaim_processing import (
    ReclaimRegistrationRemovalError, delete_reclaim_candidate, reclaim_apply_selected_candidates,
)
from spendguard.store.configuration import CONFIG_JSON


def reclaim_registered_worktrees_regression_checks():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        repo = root / "repo"
        repo.mkdir()
        with patch.dict(os.environ, {"HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1"}):
            def git(*args):
                return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True).stdout

            git("init")
            (repo / "tracked").write_text("fixture")
            git("add", "tracked")
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@invalid", "commit", "-m", "fixture")
            first, second = root / "first", root / "second"
            git("worktree", "add", "--detach", str(first))
            git("worktree", "add", "--detach", str(second))
            shutil.rmtree(second)
            normal = root / "normal"
            git("worktree", "add", "--detach", str(normal))
            from spendguard.platform.home_reclaim_capture_gate import capture_reclaim_eligibility
            policy = home_reclaim._resolved_reclaim_policy(root)
            normal_journal = ReclaimIntentJournal(root, datetime.now(timezone.utc), RuntimeError)
            wait_for_filesystem_clock_past_tree(root, normal, first)
            normal_journal.capture_evidence = capture_reclaim_eligibility(normal, 'delegate_worktrees', {'ephemeral': {}}, normal_journal.now)
            normal_journal.capture_gate_context = (root, policy, normal_journal.now, home_reclaim.HomeReclaimRefusal)
            with patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths", return_value=set()):
                _, normal_error, normal_removed = delete_reclaim_candidate(
                    "delegate_worktrees", normal, normal_journal, "lsof")
            normal_listing = git("worktree", "list", "--porcelain", "-z")
            assert normal_error is None and normal_removed and os.fsencode(str(normal)) not in normal_listing
            assert os.fsencode(str(second)) in normal_listing and not git("status", "--porcelain")
            journal = ReclaimIntentJournal(root, datetime.now(timezone.utc), RuntimeError)
            journal.capture_evidence = capture_reclaim_eligibility(first, 'delegate_worktrees', {'ephemeral': {}}, journal.now)
            journal.capture_gate_context = (root, policy, journal.now, home_reclaim.HomeReclaimRefusal)
            unlink_tree = home_reclaim_processing.reclaim_unlink_pending_tree
            original_admin = Path((first / '.git').read_text().strip().removeprefix('gitdir: '))

            def recreate_reclaim_worktree(pending, reclaim_journal):
                result = unlink_tree(pending, reclaim_journal)
                replacement = root / "replacement"
                git("worktree", "add", "--detach", str(replacement))
                replacement_admin = Path((replacement / '.git').read_text().strip().removeprefix('gitdir: '))
                replacement.rename(first)
                (replacement_admin / 'gitdir').write_text(str(first / '.git') + '\n')
                return result

            with patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths", return_value=set()), \
                 patch.object(home_reclaim_processing, "reclaim_unlink_pending_tree", side_effect=recreate_reclaim_worktree):
                _, error, removed_registration = delete_reclaim_candidate("delegate_worktrees", first, journal, "lsof")
            assert error and "registration left in place: original path exists" in str(error) and not removed_registration, error
            assert original_admin.exists() and (first / 'tracked').read_text() == 'fixture'
            listing = git("worktree", "list", "--porcelain", "-z")
            assert Path((first / '.git').read_text().strip().removeprefix('gitdir: ')).is_dir()
            assert os.fsencode(str(first)) in listing, "replacement registration was removed"
            assert os.fsencode(str(second)) in listing, "unrelated missing registration was removed"
            locked = root / "locked"
            git("worktree", "add", "--detach", str(locked))
            git("worktree", "lock", str(locked))
            try:
                refs._reclaim_registered_worktree(locked)
            except refs.ReclaimReferenceRefusal as error:
                assert "locked" in str(error)
            else:
                raise AssertionError("locked worktree was eligible")


def reclaim_registration_failure_accounting_check():
    from types import SimpleNamespace
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        candidate = root / "candidate"
        candidate.mkdir()
        categories = {"delegate_worktrees": {"deleted": 0}}
        failures = []
        error = ReclaimRegistrationRemovalError("registration removal failed")
        with patch("spendguard.platform.home_reclaim_processing.reclaim_worktree_retention_reason", return_value=None), \
             patch("spendguard.platform.home_reclaim_processing.delete_reclaim_candidate", return_value=(1, error, False)):
            freed, _ = reclaim_apply_selected_candidates(
                root, {"_reclaim_journal": SimpleNamespace(), "ephemeral": {}, "lsof_executable": "lsof"}, datetime.now(timezone.utc),
                {"delegate_worktrees": [(candidate, 1)]}, categories, [], failures,
                home_reclaim.HomeReclaimRefusal, lambda *args: None)
        assert freed == 1 and categories["delegate_worktrees"]["deleted"] == 1 and failures


def reclaim_reference_regression_checks():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        home = root / "home"
        home.mkdir()
        execution = home / "delegate-executions" / "active"
        execution.mkdir(parents=True)
        (execution / "state.json").write_text(json.dumps({"state": "running"}))
        try:
            refs.inspect_reclaim_candidate(home, "alternate", execution, datetime.now(timezone.utc))
        except refs.ReclaimReferenceRefusal as error:
            assert "unsettled execution" in str(error)
        else:
            raise AssertionError("B2 alternate category admitted running execution")
        repo = root / "repo"
        repo.mkdir()
        env = {**os.environ, "HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1"}
        def git(*args):
            return subprocess.run(["git", "-C", str(repo), *args], env=env, capture_output=True, check=True)
        git("init")
        (repo / ".gitignore").write_text("ignored\n")
        git("add", ".gitignore")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@invalid", "commit", "-m", "fixture")
        worktree = home / "delegate-worktrees" / "fixture"
        worktree.parent.mkdir()
        git("worktree", "add", "--detach", str(worktree))
        (worktree / "ignored").write_bytes(b"owned work")
        try:
            refs._reclaim_registered_worktree(worktree)
        except refs.ReclaimReferenceRefusal as error:
            assert "untracked or ignored" in str(error)
        else:
            raise AssertionError("B3 ignored work admitted")
        settings = {"safety": {"reclaim.ephemeral": {
            "alternate": {"dirname": "delegate-executions", "max_age_days": 1, "enabled": True},
            "delegate_worktrees": {"dirname": "delegate-worktrees", "max_age_days": 1, "enabled": True},
        }}}
        (home / CONFIG_JSON.name).write_text(json.dumps(settings))
        with patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths", return_value=set()):
            report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
        assert execution.exists() and worktree.exists()
        assert any(row["path"] == str(execution) and "unsettled execution" in row["reason"]
                   for row in report["refusals"])
        assert report["categories"]["delegate_worktrees"]["refused_bytes"] >= (worktree / "ignored").stat().st_size
        nested = home / "distribution-wheels" / "candidate" / "nested" / "held"
        nested.parent.mkdir(parents=True)
        nested.write_bytes(b"held")
        old = (datetime.now(timezone.utc) - timedelta(days=30)).timestamp()
        os.utime(nested, (old, old))
        alias = root / "open-alias"
        alias.symlink_to(nested)
        with alias.open("rb"):
            snapshot = home_reclaim_allocation_ownership.capture_reclaim_open_paths("lsof")
            with patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths", return_value=snapshot):
                opened_report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
            assert nested.exists() and any(row["path"] == str(nested.parents[1]) and "open file" in row["reason"]
                                           for row in opened_report["refusals"])
            try:
                home_reclaim_allocation_ownership.check_reclaim_open_paths(nested.parents[1], snapshot)
            except refs.ReclaimReferenceRefusal:
                pass
            else:
                raise AssertionError("B4 open descendant admitted")
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 2, "", "")):
            snapshot = home_reclaim_allocation_ownership.capture_reclaim_open_paths("lsof")
            try:
                home_reclaim_allocation_ownership.check_reclaim_open_paths(nested.parents[1], snapshot)
            except refs.ReclaimReferenceUnknown:
                with patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths", return_value=snapshot):
                    unknown_report = home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)
                assert nested.exists() and unknown_report["categories"]["distribution_wheels"]["could_not_evaluate"] == 1
            else:
                raise AssertionError("B4 silent failed listing admitted")
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, b"garbage", b"")):
            assert isinstance(home_reclaim_allocation_ownership.capture_reclaim_open_paths("lsof"), refs.ReclaimReferenceUnknown)
    print("OK B2 alternate owner, B3 ignored work, B4 open descendant and failed listing")


def reclaim_interrupted_registration_recovery_proof():
    for replacement in (False, True, None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            repo = root / 'repo'
            repo.mkdir()
            env = {**os.environ, 'HOME': str(root), 'GIT_CONFIG_NOSYSTEM': '1'}
            def git(*args, repository=repo, git_environment=env):
                return subprocess.run(['git', '-C', str(repository), *args], env=git_environment, check=True, capture_output=True).stdout
            git('init')
            (repo / 'tracked').write_text('fixture')
            git('add', 'tracked')
            git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@invalid', 'commit', '-m', 'fixture')
            original = root / 'worktree'
            git('worktree', 'add', '--detach', str(original))
            admin = Path((original / '.git').read_text().strip().removeprefix('gitdir: '))
            journal = ReclaimIntentJournal(root, datetime.now(timezone.utc), RuntimeError)
            from spendguard.platform.home_reclaim_capture_gate import capture_reclaim_eligibility
            policy = home_reclaim._resolved_reclaim_policy(root)
            wait_for_filesystem_clock_past_tree(root, original)
            journal.capture_evidence = capture_reclaim_eligibility(original, 'delegate_worktrees', {'ephemeral': {}}, journal.now)
            journal.capture_gate_context = (root, policy, journal.now, home_reclaim.HomeReclaimRefusal)
            with patch.object(home_reclaim_allocation_ownership, 'capture_reclaim_open_paths', return_value=set()), \
                 patch.object(journal, 'remove_registration', side_effect=SystemExit('interrupted')):
                try:
                    delete_reclaim_candidate('delegate_worktrees', original, journal, 'lsof')
                except SystemExit:
                    pass
                else:
                    raise AssertionError('interruption did not occur')
            if replacement is True:
                other = root / 'replacement'
                git('worktree', 'add', '--detach', str(other))
                replacement_admin = Path((other / '.git').read_text().strip().removeprefix('gitdir: '))
                other.rename(original)
                (replacement_admin / 'gitdir').write_text(str(original / '.git') + '\n')
            with patch.object(home_reclaim_allocation_ownership, 'capture_reclaim_open_paths', return_value=set()):
                if replacement is None:
                    independent = root / 'distribution-wheels' / 'candidate'
                    independent.parent.mkdir(exist_ok=True)
                    independent.write_text('discard')
                    wait_for_filesystem_clock_past_tree(root, independent)
                    with patch('spendguard.platform.home_reclaim_registration.reclaim_remove_registration',
                               side_effect=PermissionError('unreadable')):
                        unreadable = home_reclaim.reclaim_home_artifacts(home=str(root), apply=True)
                    assert admin.exists() and not independent.exists(), unreadable
                    assert any('registration left in place: unreadable' in item['reason'] for item in unreadable['failures']), unreadable
                    assert json.loads((root / '.reclaim-journal.json').read_text()), unreadable
                report = home_reclaim.reclaim_home_artifacts(home=str(root), apply=True)
                later = home_reclaim.reclaim_home_artifacts(home=str(root), apply=True)
            if replacement is True:
                assert admin.exists() and replacement_admin.exists() and original.exists(), report
                assert any('registration left in place: original path exists' in item['reason'] for item in report['failures']), report
            else:
                assert not admin.exists() and os.fsencode(str(original)) not in git('worktree', 'list', '--porcelain', '-z'), report
                assert str(original) in report['registrations_pruned'], report
            assert not later['registrations_pruned'] and not later['failures'], later
            assert not json.loads((root / '.reclaim-journal.json').read_text())


if __name__ == "__main__":
    reclaim_interrupted_registration_recovery_proof()
    reclaim_registered_worktrees_regression_checks()
    reclaim_registration_failure_accounting_check()
    reclaim_reference_regression_checks()
