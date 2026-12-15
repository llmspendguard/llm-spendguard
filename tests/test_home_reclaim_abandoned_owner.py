"""End-to-end proofs for reclaiming lost delegate owners after the configured age."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-abandoned-owner-")

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
from unittest.mock import patch

from spendguard.platform import home_reclaim
from spendguard.platform.home_reclaim_processing import delete_reclaim_candidate
from spendguard.platform.home_reclaim_references import ReclaimReferenceRefusal
from spendguard.store.configuration import CONFIG_JSON

OLD_AGE_HOURS = 48
YOUNG_AGE_HOURS = 12
LARGER_CUTOFF_HOURS = 72
SMALLER_CUTOFF_HOURS = 6
ARCHIVE_FIXTURE_DIRECTORY = '.reclaim-archive'
ARCHIVE_FIXTURE_MANIFEST = 'manifest.json'
ARCHIVE_FIXTURE_BUNDLE = 'commits.bundle'
ARCHIVE_FIXTURE_TREE = 'worktree.tar'


def set_abandoned_fixture_age(path, hours):
    stamp = (datetime.now(timezone.utc) - timedelta(hours=hours)).timestamp()
    for root, directories, files in os.walk(path, topdown=False):
        for name in files + directories:
            os.utime(Path(root) / name, (stamp, stamp), follow_symlinks=False)
        os.utime(root, (stamp, stamp))


def write_abandoned_fixture_settings(home, cutoff=None):
    settings = {"safety": {"reclaim.ephemeral": {
        category: {"dirname": dirname, "max_age_days": 0, "enabled": True}
        for category, dirname in (("delegate_executions", "delegate-executions"),
                                  ("delegate_worktrees", "delegate-worktrees"))
    }}}
    if cutoff is not None:
        settings["safety"]["reclaim.delegate_abandonment_age_hours"] = cutoff
    (home / CONFIG_JSON.name).write_text(json.dumps(settings))


def create_abandoned_execution(home, name, hours):
    execution = home / "delegate-executions" / name
    execution.mkdir(parents=True)
    (execution / "state.json").write_text(json.dumps({"state": "lost"}))
    set_abandoned_fixture_age(execution, hours)
    return execution


def apply_abandoned_fixture(home, open_paths=frozenset()):
    with patch("spendguard.platform.home_reclaim_allocation_ownership.capture_reclaim_open_paths", return_value=open_paths):
        return home_reclaim.reclaim_home_artifacts(home=str(home), apply=True)


def prove_abandoned_execution_age_and_open_file():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        write_abandoned_fixture_settings(home)
        old = create_abandoned_execution(home, "old", OLD_AGE_HOURS)
        young = create_abandoned_execution(home, "young", YOUNG_AGE_HOURS)
        held = create_abandoned_execution(home, "held", OLD_AGE_HOURS)
        finished = create_abandoned_execution(home, "finished", OLD_AGE_HOURS)
        (finished / "state.json").write_text(json.dumps({"state": "success"}))
        set_abandoned_fixture_age(finished, OLD_AGE_HOURS)
        report = apply_abandoned_fixture(home, {(held / "state.json").resolve()})
        summary = report["categories"]["delegate_executions"]
        assert old.exists() and finished.exists(), report
        assert young.exists() and held.exists(), report
        assert summary["could_not_evaluate"] == 0, report
        assert any(item["path"] == str(old) and "record must be retained" in item["reason"]
                   for item in report["refusals"]), report
        assert any(item["path"] == str(young) and "waiting" in item["reason"]
                   for item in report["refusals"]), report
        assert any(item["path"] == str(held) and "open file" in item["reason"] for item in report["refusals"]), report
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        write_abandoned_fixture_settings(home, LARGER_CUTOFF_HOURS)
        old = create_abandoned_execution(home, "cutoff", OLD_AGE_HOURS)
        report = apply_abandoned_fixture(home)
        assert old.exists() and report["categories"]["delegate_executions"]["could_not_evaluate"] == 0, report
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        write_abandoned_fixture_settings(home, SMALLER_CUTOFF_HOURS)
        young = create_abandoned_execution(home, "lower-cutoff", YOUNG_AGE_HOURS)
        report = apply_abandoned_fixture(home)
        assert young.exists() and report["categories"]["delegate_executions"]["could_not_evaluate"] == 0, report


def prove_young_lost_owner_waits_without_unknown_evidence():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        write_abandoned_fixture_settings(home)
        young = create_abandoned_execution(home, "waiting", YOUNG_AGE_HOURS)
        report = apply_abandoned_fixture(home)
        assert young.exists(), report
        assert report["categories"]["delegate_executions"]["could_not_evaluate"] == 0, report
        assert any(item["path"] == str(young) and "waiting" in item["reason"]
                   for item in report["refusals"]), report


def prove_pending_execution_remains_protected():
    try:
        delete_reclaim_candidate("delegate_executions", Path(".reclaim-pending-fixture"), None, None)
    except ReclaimReferenceRefusal:
        return
    raise AssertionError("pending execution deletion was not refused")


def prove_abandoned_clean_worktree_removed():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        home, repo = root / "home", root / "repo"
        home.mkdir()
        repo.mkdir()
        env = {**os.environ, "HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1"}
        def fixture_git(*args):
            return subprocess.run(["git", "-C", str(repo), *args], env=env, check=True, capture_output=True).stdout
        fixture_git("init")
        (repo / "tracked").write_text("original")
        fixture_git("add", "tracked")
        fixture_git("-c", "user.name=Fixture", "-c", "user.email=fixture@invalid", "commit", "-m", "fixture")
        worktree = home / "delegate-worktrees" / "worktree"
        worktree.parent.mkdir()
        fixture_git("worktree", "add", "--detach", str(worktree))
        execution = create_abandoned_execution(home, "owner", OLD_AGE_HOURS)
        (execution / "worktree.json").write_text(json.dumps({"path": str(worktree)}))
        set_abandoned_fixture_age(execution, OLD_AGE_HOURS)
        set_abandoned_fixture_age(worktree, OLD_AGE_HOURS)
        write_abandoned_fixture_settings(home)
        report = apply_abandoned_fixture(home)
        assert not worktree.exists(), report
        assert os.fsencode(str(worktree)) not in fixture_git("worktree", "list", "--porcelain", "-z"), report
        assert report["categories"]["delegate_worktrees"]["abandoned"] == 1, report


def prove_abandoned_dirty_worktree_archive_restores():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        home, repo = root / 'home', root / 'repo'
        home.mkdir()
        repo.mkdir()
        env = {**os.environ, 'HOME': str(root), 'GIT_CONFIG_NOSYSTEM': '1'}
        def archive_fixture_git(cwd, *args):
            return subprocess.run(['git', '-C', str(cwd), *args], env=env, check=True, capture_output=True).stdout
        archive_fixture_git(repo, 'init')
        (repo / 'tracked').write_text('baseline')
        archive_fixture_git(repo, 'add', 'tracked')
        archive_fixture_git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@invalid', 'commit', '-m', 'baseline')
        worktree = home / 'delegate-worktrees' / 'worktree'
        worktree.parent.mkdir()
        archive_fixture_git(repo, 'worktree', 'add', '--detach', str(worktree))
        (worktree / 'tracked').write_text('unpushed commit')
        archive_fixture_git(worktree, 'add', 'tracked')
        archive_fixture_git(worktree, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@invalid', 'commit', '-m', 'unpushed')
        commit = archive_fixture_git(worktree, 'rev-parse', 'HEAD').decode().strip()
        (worktree / 'tracked').write_text('uncommitted')
        (worktree / 'untracked').write_text('unsaved')
        (worktree / '.gitignore').write_text('ignored\n')
        (worktree / 'ignored').write_text('ignored content')
        (worktree / 'link').symlink_to('untracked')
        execution = create_abandoned_execution(home, 'owner', OLD_AGE_HOURS)
        (execution / 'worktree.json').write_text(json.dumps({'path': str(worktree)}))
        set_abandoned_fixture_age(execution, OLD_AGE_HOURS)
        set_abandoned_fixture_age(worktree, OLD_AGE_HOURS)
        write_abandoned_fixture_settings(home)
        report = apply_abandoned_fixture(home)
        assert not worktree.exists(), report
        manifests = list((home / ARCHIVE_FIXTURE_DIRECTORY).glob('*/' + ARCHIVE_FIXTURE_MANIFEST))
        assert len(manifests) == 1, report
        archive = manifests[0].parent
        restored = root / 'restored'
        subprocess.run(['git', 'clone', '--no-checkout', str(archive / ARCHIVE_FIXTURE_BUNDLE), str(restored)],
                       env=env, check=True, capture_output=True)
        archive_fixture_git(restored, 'checkout', '--detach', commit)
        with tarfile.open(archive / ARCHIVE_FIXTURE_TREE) as saved:
            for member in saved.getmembers():
                if member.name not in ('.', './.git'):
                    saved.extract(member, restored, filter='data')
        assert (restored / 'tracked').read_text() == 'uncommitted'
        assert (restored / 'untracked').read_text() == 'unsaved'
        assert (restored / 'ignored').read_text() == 'ignored content'
        assert (restored / 'link').is_symlink()
        assert archive_fixture_git(restored, 'show', f'{commit}:tracked') == b'unpushed commit'


if __name__ == "__main__":
    prove_abandoned_execution_age_and_open_file()
    prove_pending_execution_remains_protected()
    prove_young_lost_owner_waits_without_unknown_evidence()
    prove_abandoned_clean_worktree_removed()
    prove_abandoned_dirty_worktree_archive_restores()
    print("OK abandoned execution age, open file, configurable cutoff, and clean worktree")
