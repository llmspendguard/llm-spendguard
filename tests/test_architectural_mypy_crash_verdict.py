"""Mypy tool failures must not be mistaken for ordinary type diagnostics."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-architectural-mypy-crash-verdict-")
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from spendguard.analyze.assurance import architectural_fitness


def verify_architectural_mypy_crash_verdict():
    with TemporaryDirectory() as directory, patch.object(
        architectural_fitness, "load_architectural_fitness_baseline", return_value={"type_scope": []}
    ), patch.object(architectural_fitness.subprocess, "run") as run:
        run.return_value = SimpleNamespace(returncode=2, stdout="", stderr="INTERNAL ERROR: tool crashed")
        crashed = architectural_fitness.run_architectural_fitness_gate(context={"repo_root": Path(directory)}, invariant="types")
        assert crashed.status == "UNREVIEWED"
        assert "tool crashed" in crashed.detail
        run.return_value = SimpleNamespace(returncode=1, stdout="type error", stderr="")
        assert architectural_fitness.run_architectural_fitness_gate(context={"repo_root": Path(directory)}, invariant="types").status == "FAIL"


def verify_architectural_mypy_ignores_corrupt_repository_cache():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        (root / 'mypy.ini').write_text('[mypy]\nsqlite_cache = True\n')
        (root / 'sample.py').write_text('value: int = 1\n')
        subprocess.run([sys.executable, '-m', 'mypy', '--no-incremental', 'sample.py'], cwd=root, check=True, capture_output=True)
        shards = list((root / '.mypy_cache').rglob('*.db'))
        assert shards, 'mypy did not create SQLite cache shards'
        for shard in shards:
            shard.write_bytes(b'not a sqlite database')
        with patch.object(architectural_fitness, 'load_architectural_fitness_baseline', return_value={'type_scope': ['sample.py']}):
            result = architectural_fitness.run_architectural_fitness_gate(context={'repo_root': root}, invariant='types')
        assert result.status == 'PASS', (result.status, result.detail, result.evidence)


if __name__ == '__main__':
    verify_architectural_mypy_crash_verdict()
    print("mypy crash UNREVIEWED; type errors FAIL")
    verify_architectural_mypy_ignores_corrupt_repository_cache()
    print('mypy corrupt repository cache: PASS')
