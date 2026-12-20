"""The shard records source state before CI writes its test evidence."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-shard-git-snapshot-")

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import conftest
from scripts.test import chunked_suite

SHARD_GIT_SNAPSHOT_ENV = "SPENDGUARD_TEST_SHARD_DEPENDENCY_MAP"
SHARD_GIT_ROOT = Path(__file__).resolve().parent.parent


def test_shard_map_snapshots_git_before_duration_evidence():
    git_dir = subprocess.check_output(["git", "rev-parse", "--absolute-git-dir"], cwd=SHARD_GIT_ROOT, text=True).strip()
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=SHARD_GIT_ROOT, text=True).strip()
    archive = subprocess.check_output(["git", "archive", "HEAD"], cwd=SHARD_GIT_ROOT)
    for initially_dirty in (False, True):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / "checkout"
            checkout.mkdir()
            index = root / "index"
            subprocess.run(["git", "read-tree", "HEAD"], cwd=SHARD_GIT_ROOT,
                           env={**os.environ, "GIT_INDEX_FILE": str(index)}, check=True)
            with tarfile.open(fileobj=io.BytesIO(archive)) as contents:
                contents.extractall(checkout, filter="data")
            output = root / "map.json"
            evidence = checkout / "gate-duration-records" / "duration.json"
            if initially_dirty:
                (checkout / "user-change").write_text("dirty")
            records = Path(str(output) + ".records") / "sample"
            records.mkdir(parents=True)
            (records / "result.json").write_text(json.dumps({"sample": {}}))
            session = SimpleNamespace(config=SimpleNamespace())
            environment = {SHARD_GIT_SNAPSHOT_ENV: str(output), "GIT_DIR": git_dir,
                           "GIT_WORK_TREE": str(checkout), "GIT_INDEX_FILE": str(index), "GIT_OPTIONAL_LOCKS": "0"}
            with patch.dict(os.environ, environment), patch.object(chunked_suite, "REPO", checkout), \
                    patch.object(chunked_suite, "chunked_dependency_map_envelope", side_effect=lambda r, c, d: {"tests": r, "commit": c, "dirty": d}), \
                    patch.object(chunked_suite, "chunked_recording_survivors", return_value=[]):
                if hasattr(conftest, "pytest_sessionstart"):
                    conftest.pytest_sessionstart(session)
                evidence.parent.mkdir()
                evidence.write_text("{}")
                conftest.pytest_sessionfinish(session, 0)
            result = json.loads(output.read_text())
            assert result["commit"] == commit
            assert result["dirty"] is initially_dirty


if __name__ == "__main__":
    test_shard_map_snapshots_git_before_duration_evidence()
    print("pytest shard git snapshot: PASS")
