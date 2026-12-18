"""Reclaim never consults a previously cached home when given another home."""
from __future__ import annotations

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-home-reclaim-isolated-config-")

from datetime import datetime, timezone
import builtins
import contextlib
import json
import importlib
import os
from pathlib import Path
import pwd
import sqlite3
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="reclaim-isolation-")

def reclaim_isolated_config_check():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        home = root / "isolated"
        prior = root / "prior"
        account = root / "account"
        home.mkdir()
        prior.mkdir()
        account.mkdir()
        real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        source_root = Path(__file__).resolve().parents[1]
        original_open = Path.open
        original_stat = Path.stat
        builtin_open = builtins.open
        os_open = os.open
        accesses = []

        def tracked_open(path, *args, **kwargs):
            if path.is_relative_to(prior) or (path.is_relative_to(real_home) and not path.is_relative_to(source_root)):
                accesses.append(path)
                raise AssertionError(f"prior home opened: {path}")
            return original_open(path, *args, **kwargs)

        def tracked_stat(path, *args, **kwargs):
            if path.is_relative_to(prior) or (path.is_relative_to(real_home) and not path.is_relative_to(source_root)):
                accesses.append(path)
                raise AssertionError(f"prior home inspected: {path}")
            return original_stat(path, *args, **kwargs)

        def tracked_builtin_open(path, *args, **kwargs):
            if isinstance(path, (str, bytes, os.PathLike)):
                candidate = Path(os.fsdecode(path))
                if (candidate.is_relative_to(real_home) and not candidate.is_relative_to(source_root)) or candidate.is_relative_to(prior):
                    accesses.append(candidate)
                    raise AssertionError(f"outside home opened: {candidate}")
            return builtin_open(path, *args, **kwargs)

        def tracked_os_open(path, *args, **kwargs):
            if isinstance(path, (str, bytes, os.PathLike)):
                candidate = Path(os.fsdecode(path))
                if (candidate.is_relative_to(real_home) and not candidate.is_relative_to(source_root)) or candidate.is_relative_to(prior):
                    accesses.append(candidate)
                    raise AssertionError(f"outside home opened: {candidate}")
            return os_open(path, *args, **kwargs)

        with contextlib.chdir(home), patch.dict(os.environ, {"SPENDGUARD_HOME": str(home)}), \
             patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(account))), \
             patch.object(Path, "open", tracked_open), patch.object(Path, "stat", tracked_stat), \
             patch.object(builtins, "open", tracked_builtin_open), patch.object(os, "open", tracked_os_open):
            from spendguard.platform import home_reclaim
            from spendguard.platform.home_reclaim_references import _reclaim_owner_locations
            from spendguard.store.configuration import config_store

            importlib.import_module("spendguard.manage.token_operations.delegate_jobs")
            importlib.import_module("spendguard.manage.token_operations.execution_journal")
            # Reclaim can open SQLite while the isolation audit hook is active.
            with tempfile.NamedTemporaryFile(dir=home) as database:
                with sqlite3.connect(database.name):
                    pass
            config_name = config_store.CONFIG_JSON.name
            (home / config_name).write_text(json.dumps({"delegate": {"jobs_db_path": "custom.db"},
                                                        "safety": {"reclaim.caches": {}}}))
            prior_config = prior / config_name
            with patch.object(config_store, "CONFIG_JSON", prior_config):
                database, _ = _reclaim_owner_locations(home)
                report = home_reclaim.reclaim_home_artifacts(home=str(home), now_utc=datetime.now(timezone.utc).isoformat())
        return not accesses and database == home / "custom.db" and report["home"] == str(home)


if __name__ == "__main__":
    passed = reclaim_isolated_config_check()
    print(f"{'OK' if passed else 'FAIL'} reclaim configuration stays in isolated home")
    raise SystemExit(not passed)
