"""Offline children receive a prepared shared tiktoken cache."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-tiktoken-preparation-")

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.test import chunked_suite  # noqa: E402

TIKTOKEN_PREPARATION_WORKERS = 12
TIKTOKEN_PREPARATION_SCALE = 1
TIKTOKEN_PREPARATION_CACHE_NAME = "new-cache"
TIKTOKEN_PREPARATION_FAILURE_STDERR = "complete loader failure evidence"


def test_child_prepares_missing_tiktoken_cache():
    with tempfile.TemporaryDirectory() as root:
        cache = Path(root) / TIKTOKEN_PREPARATION_CACHE_NAME
        calls = []
        with patch.object(chunked_suite, "GATE_AMBIENT_TIKTOKEN_CACHE_DIRECTORY", str(cache)):
            with patch.object(chunked_suite, "load_chunked_tiktoken_encodings", calls.append, create=True):
                environment = chunked_suite._child_env(root, root, TIKTOKEN_PREPARATION_SCALE)
        assert cache.is_dir()
        assert calls == [str(cache)]
        assert environment[chunked_suite.GATE_TIKTOKEN_CACHE_ENV_NAME] == str(cache)


def test_concurrent_tiktoken_preparation_runs_loader_once():
    with tempfile.TemporaryDirectory() as root:
        cache = Path(root) / TIKTOKEN_PREPARATION_CACHE_NAME
        calls = []
        with ThreadPoolExecutor(max_workers=TIKTOKEN_PREPARATION_WORKERS) as pool:
            list(pool.map(lambda _: chunked_suite.prepare_chunked_tiktoken_cache(cache, calls.append),
                          range(TIKTOKEN_PREPARATION_WORKERS)))
        assert calls == [str(cache)]


def test_tiktoken_preparation_reports_complete_failure():
    with tempfile.TemporaryDirectory() as root:
        cache = Path(root) / TIKTOKEN_PREPARATION_CACHE_NAME
        def fail_loader(path):
            raise subprocess.CalledProcessError(1, str(path), stderr=TIKTOKEN_PREPARATION_FAILURE_STDERR)
        try:
            chunked_suite.prepare_chunked_tiktoken_cache(cache, fail_loader)
        except chunked_suite.ChunkedTiktokenPreparationError as error:
            message = str(error)
            assert str(cache) in message and TIKTOKEN_PREPARATION_FAILURE_STDERR in message
            assert "--prepare-tiktoken-cache" in message and "TIKTOKEN_CACHE_DIR" in message
            assert "network" in message and "isolation violated" not in message
        else:
            raise AssertionError("failed loader was accepted")


if __name__ == "__main__":
    test_child_prepares_missing_tiktoken_cache()
    test_concurrent_tiktoken_preparation_runs_loader_once()
    test_tiktoken_preparation_reports_complete_failure()
