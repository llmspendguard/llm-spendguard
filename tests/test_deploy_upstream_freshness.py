"""Deploy must not promote a checkout behind its freshly fetched upstream."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-deploy-upstream-")

import pathlib
import subprocess
import tempfile
import warnings
from unittest.mock import patch

from spendguard import config, release


with tempfile.TemporaryDirectory(prefix="sg-deploy-upstream-repos-") as deploy_fixture_dir:
    deploy_fixture_root = pathlib.Path(deploy_fixture_dir)
    remote_repo = deploy_fixture_root / "remote.git"
    author_repo = deploy_fixture_root / "author"
    checkout_repo = deploy_fixture_root / "checkout"

    def deploy_fixture_git(*args, cwd=deploy_fixture_root):
        return subprocess.run(["git", *map(str, args)], cwd=cwd, check=True,
                              capture_output=True, text=True).stdout.strip()

    deploy_fixture_git("init", "--bare", remote_repo)
    deploy_fixture_git("clone", remote_repo, author_repo)
    deploy_fixture_git("config", "user.name", "Fixture Author", cwd=author_repo)
    deploy_fixture_git("config", "user.email", "fixture@example.invalid", cwd=author_repo)
    (author_repo / "content").write_text("first\n")
    deploy_fixture_git("add", "content", cwd=author_repo)
    deploy_fixture_git("commit", "-m", "first", cwd=author_repo)
    deploy_fixture_git("push", "--set-upstream", "origin", "HEAD", cwd=author_repo)
    deploy_fixture_git("clone", remote_repo, checkout_repo)
    (author_repo / "content").write_text("second\n")
    deploy_fixture_git("commit", "-am", "second", cwd=author_repo)
    deploy_fixture_git("push", cwd=author_repo)
    with patch.object(release, "_src_root", return_value=checkout_repo), \
            patch.object(config, "HOME", deploy_fixture_root / "state"):
        try:
            release.promote_release()
        except ValueError as error:
            assert "behind upstream" in str(error), str(error)
        else:
            raise AssertionError("stale checkout was promoted")
        assert release.green_pointer() is None
        actual_git_probe = release._git_src

        def deploy_fixture_offline_git(*args):
            return None if args == ("fetch",) else actual_git_probe(*args)

        with patch.object(release, "_git_src", side_effect=deploy_fixture_offline_git), \
                warnings.catch_warnings(record=True) as offline_warnings:
            warnings.simplefilter("always")
            try:
                release.promote_release()
            except ValueError as error:
                assert "behind upstream" in str(error), str(error)
            else:
                raise AssertionError("offline stale checkout was promoted")
            assert any("last known upstream" in str(item.message) for item in offline_warnings)
        deploy_fixture_git("merge", "--ff-only", "@{upstream}", cwd=checkout_repo)
        assert release.promote_release()["sha"] == deploy_fixture_git("rev-parse", "HEAD", cwd=checkout_repo)
        with patch.object(release, "_git_src", side_effect=deploy_fixture_offline_git), \
                warnings.catch_warnings(record=True) as offline_warnings:
            warnings.simplefilter("always")
            assert release.promote_release()["sha"]
            assert any("last known upstream" in str(item.message) for item in offline_warnings)

print("OK test_deploy_upstream_freshness")
