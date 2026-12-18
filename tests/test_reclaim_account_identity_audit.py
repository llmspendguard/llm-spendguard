"""Reclaim's home-access check tolerates the isolated SQLite account guard."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-reclaim-account-identity-")

import pwd
import sqlite3
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from spendguard.platform import home_reclaim
from test_home_reclaim_isolated_config import reclaim_isolated_config_check


def test_reclaim_config_with_guarded_sqlite_account_lookup():
    original_reclaim = home_reclaim.reclaim_home_artifacts

    def reclaim_with_sqlite_audit(*args, **kwargs):
        with tempfile.NamedTemporaryFile(dir=kwargs["home"]) as database:
            with sqlite3.connect(database.name):
                pass
        return original_reclaim(*args, **kwargs)

    with tempfile.TemporaryDirectory() as account:
        with patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=account)), \
             patch.object(home_reclaim, "reclaim_home_artifacts", reclaim_with_sqlite_audit):
            assert reclaim_isolated_config_check()


if __name__ == "__main__":
    test_reclaim_config_with_guarded_sqlite_account_lookup()
    print("[OK] reclaim configuration with guarded SQLite account lookup")
