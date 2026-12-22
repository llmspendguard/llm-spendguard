"""Codex session progress survives interruption between digested files."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-codex-checkpoint-")

import copy
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard import codex


def test_codex_interrupted_update_checkpoints():
    with tempfile.TemporaryDirectory() as directory:
        paths = [Path(directory) / f"{index}.jsonl" for index in range(3)]
        for path in paths:
            path.touch()
        snapshots = []
        original_digest = lambda path: {"sid": Path(path).name}

        def interrupted_digest(path):
            if path == str(paths[-1]):
                raise RuntimeError("interrupted")
            return original_digest(path)

        with patch.object(codex, "_sessions_dir", return_value=directory), \
             patch.object(codex.glob, "glob", return_value=list(map(str, paths))), \
             patch.object(codex, "_CODEX_SAVE_INTERVAL_FILES", 1, create=True), \
             patch.object(codex, "_save_state", side_effect=lambda state: snapshots.append(copy.deepcopy(state))), \
             patch.object(codex, "_digest", side_effect=interrupted_digest):
            try:
                codex.update({"sessions": {}, "cls": {}})
            except RuntimeError:
                pass
            else:
                raise AssertionError("interruption was not raised")
            assert snapshots and len(snapshots[-1]["sessions"]) == len(paths) - 1
            with patch.object(codex, "_digest", side_effect=original_digest):
                resumed, changed = codex.update(snapshots[-1])
                uninterrupted, _ = codex.update({"sessions": {}, "cls": {}})
            assert changed == 1
            assert resumed == uninterrupted


if __name__ == "__main__":
    test_codex_interrupted_update_checkpoints()
