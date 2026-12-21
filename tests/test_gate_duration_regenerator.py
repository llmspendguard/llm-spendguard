"""Regressions for shard timing artifact and local-log refresh."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-gate-duration-regenerator-", enabled=__name__ == "__main__")

import json
from pathlib import Path
import subprocess
import sys
import tempfile

GATE_REGEN_SCRIPT = Path(__file__).resolve().parents[1] / "scripts/test/regenerate_gate_durations.py"
GATE_REGEN_NODE_A = "tests/test_runner.py::test_script[test_example.py]"
GATE_REGEN_NODE_B = "tests/test_runner.py::test_script[test_other.py]"
GATE_REGEN_OTHER_CASE = "tests/chaos/test_chaos_runner.py::test_contract"


def verify_gate_regenerator_recent_ci_median():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        manifest = root / "manifest.json"
        manifest.write_text(json.dumps({"durations": {GATE_REGEN_OTHER_CASE: 7, GATE_REGEN_NODE_A: 20},
                                        "shard_count": 1, "schema_version": 1}))
        (root / "test_example.py").touch()
        records = root / "gate-duration-records"
        records.mkdir()
        (root / "gate-coverage-manifest.json").write_text('{"coverage": true}')
        for index in range(12):
            (records / f"{index}.json").write_text(json.dumps({"nodeid": GATE_REGEN_NODE_A,
                "seconds": index, "observed_at": f"2026-12-{index + 1:02d}T00:00:00+00:00"}))
        subprocess.run([sys.executable, str(GATE_REGEN_SCRIPT), "--manifest", str(manifest),
                        "--tests-directory", str(root), "--records", str(root)], check=True)
        actual = json.loads(manifest.read_text())
        assert actual["durations"][GATE_REGEN_NODE_A] == 6.5
        assert actual["durations"][GATE_REGEN_OTHER_CASE] == 7
        assert actual["updated_at"] == "2026-12-12T00:00:00+00:00"


def verify_gate_regenerator_uses_local_file_medians():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        manifest = root / "manifest.json"
        manifest.write_text(json.dumps({"durations": {GATE_REGEN_NODE_A: 4, GATE_REGEN_OTHER_CASE: 7},
                                        "shard_count": 1, "schema_version": 1}))
        (root / "test_example.py").touch()
        (root / "test_other.py").touch()
        log = root / "run.log"
        log.write_text("[hook-less CI] starting\n[file] PASS: test_example.py (1.00s)\n"
                       "[file] PASS: test_other.py (5.00s)\n[hook-less CI] PASS: all files passed\n"
                       "[hooked development] starting\n[file] PASS: test_example.py (3.00s)\n"
                       "[file] PASS: test_other.py (5.00s)\n[hooked development] PASS: all files passed\n")
        result = subprocess.run([sys.executable, str(GATE_REGEN_SCRIPT), "--manifest", str(manifest),
                                 "--tests-directory", str(root), "--local-log", str(log)],
                                check=True, capture_output=True, text=True)
        actual = json.loads(manifest.read_text())
        assert result.returncode == 0
        assert actual["durations"][GATE_REGEN_NODE_A] == 2
        assert actual["durations"][GATE_REGEN_NODE_B] == 5
        assert actual["durations"][GATE_REGEN_OTHER_CASE] == 7


def verify_gate_regenerator_single_mode_is_complete():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "test_example.py").touch()
        manifest = root / "manifest.json"
        original = json.dumps({"durations": {GATE_REGEN_NODE_A: 4}, "shard_count": 1, "schema_version": 1})
        manifest.write_text(original)
        log = root / "run.log"
        command = [sys.executable, str(GATE_REGEN_SCRIPT), "--manifest", str(manifest),
                   "--tests-directory", str(root), "--local-log", str(log)]
        passing = "[hook-less CI] starting\n[file] PASS: test_example.py (2.00s)\n[hook-less CI] PASS: all files passed\n"
        log.write_text(passing + "[hooked development] starting\n")
        assert subprocess.run(command, capture_output=True).returncode != 0
        assert manifest.read_text() == original
        log.write_text(passing.replace("[file] PASS:", "[file] FAIL: test_example.py\n[file] PASS:"))
        assert subprocess.run(command, capture_output=True).returncode != 0
        assert manifest.read_text() == original
        log.write_text(passing)
        subprocess.run(command, check=True)
        assert json.loads(manifest.read_text())["durations"][GATE_REGEN_NODE_A] == 2
        (root / "test_other.py").touch()
        manifest.write_text(json.dumps({"durations": {GATE_REGEN_NODE_A: 4, GATE_REGEN_NODE_B: 8},
                                        "shard_count": 1, "schema_version": 1}))
        other_log = root / "other.log"
        other_log.write_text(passing.replace("test_example.py", "test_other.py").replace("2.00s", "3.00s"))
        subprocess.run([*command, str(other_log)], check=True)
        assert json.loads(manifest.read_text())["durations"][GATE_REGEN_NODE_B] == 3


def verify_gate_regenerator_refuses_incomplete_refresh():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for name in ("test_example.py", "test_other.py"):
            (root / name).touch()
        manifest = root / "manifest.json"
        original = json.dumps({"durations": {GATE_REGEN_NODE_A: 4, GATE_REGEN_NODE_B: 8},
                               "shard_count": 1, "schema_version": 1})
        manifest.write_text(original)
        records = root / "gate-duration-records"
        records.mkdir()
        (records / "first.json").write_text(json.dumps({"nodeid": GATE_REGEN_NODE_A,
            "seconds": 1, "observed_at": "2026-12-01T00:00:00+00:00"}))
        log = root / "run.log"
        log.write_text("[hook-less CI] starting\n[file] PASS: test_example.py (1.00s)\n"
                       "[file] PASS: test_other.py (2.00s)\n[hook-less CI] PASS: all files passed\n"
                       "[hooked development] starting\n[file] PASS: test_example.py (1.00s)\n"
                       "[hooked development] PASS: all files passed\n")
        for source in (("--records", str(root)), ("--local-log", str(log))):
            result = subprocess.run([sys.executable, str(GATE_REGEN_SCRIPT), "--manifest", str(manifest),
                                     "--tests-directory", str(root), *source], capture_output=True, text=True)
            assert result.returncode != 0
            assert manifest.read_text() == original

def verify_gate_regenerator_supplements_ci_with_passing_partial_log():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for name in ("test_example.py", "test_other.py"):
            (root / name).touch()
        manifest = root / "manifest.json"
        original = json.dumps({"durations": {GATE_REGEN_NODE_A: 4}, "shard_count": 1, "schema_version": 1})
        manifest.write_text(original)
        records = root / "gate-duration-records"
        records.mkdir()
        (records / "first.json").write_text(json.dumps({"nodeid": GATE_REGEN_NODE_A,
            "seconds": 8, "observed_at": "2026-12-01T00:00:00+00:00"}))
        log = root / "run.log"
        command = [sys.executable, str(GATE_REGEN_SCRIPT), "--manifest", str(manifest),
                   "--tests-directory", str(root), "--records", str(root), "--local-log", str(log)]
        for bad_log in ("[file] PASS: test_example.py (1.00s)\nOK: 2/2 files passed\n",
                        "[file] PASS: test_other.py (2.00s)\nFAIL: 1/2 files passed\n",
                        "[file] PASS: test_other.py (2.00s)\n"):
            log.write_text(bad_log)
            assert subprocess.run(command, capture_output=True).returncode != 0
            assert manifest.read_text() == original
        log.write_text("[file] PASS: test_example.py (1.00s)\n[file] PASS: test_other.py (2.00s)\n"
                       "[chaos] PASS: tests/chaos\nOK: 3/3 files passed\n")
        subprocess.run(command, check=True)
        actual = json.loads(manifest.read_text())["durations"]
        assert actual[GATE_REGEN_NODE_A] == 8
        assert actual[GATE_REGEN_NODE_B] == 2


def verify_gate_regenerator_supplements_multiple_two_mode_logs():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for name in ("test_example.py", "test_other.py"):
            (root / name).touch()
        manifest = root / "manifest.json"
        manifest.write_text(json.dumps({"durations": {GATE_REGEN_NODE_A: 400, GATE_REGEN_NODE_B: 500},
                                        "shard_count": 1, "schema_version": 1}))
        records = root / "gate-duration-records"
        records.mkdir()
        (records / "first.json").write_text(json.dumps({"nodeid": GATE_REGEN_NODE_A,
            "seconds": 8, "observed_at": "2026-12-01T00:00:00+00:00"}))
        logs = []
        for index, seconds in enumerate((2, 4)):
            log = root / f"run-{index}.log"
            log.write_text("".join(f"[{mode}] starting\n[file] PASS: test_example.py (99.00s)\n"
                                   f"[file] PASS: test_other.py ({seconds}.00s)\n"
                                   f"[{mode}] PASS: all files passed\n"
                                   for mode in ("hook-less CI", "hooked development")))
            logs.append(log)
        subprocess.run([sys.executable, str(GATE_REGEN_SCRIPT), "--manifest", str(manifest),
                        "--tests-directory", str(root), "--records", str(root), "--local-log",
                        *(str(log) for log in logs)], check=True)
        actual = json.loads(manifest.read_text())["durations"]
        assert actual[GATE_REGEN_NODE_A] == 8
        assert actual[GATE_REGEN_NODE_B] == 3


if __name__ == "__main__":
    verify_gate_regenerator_recent_ci_median()
    verify_gate_regenerator_uses_local_file_medians()
    verify_gate_regenerator_single_mode_is_complete()
    verify_gate_regenerator_refuses_incomplete_refresh()
    verify_gate_regenerator_supplements_ci_with_passing_partial_log()
    verify_gate_regenerator_supplements_multiple_two_mode_logs()
