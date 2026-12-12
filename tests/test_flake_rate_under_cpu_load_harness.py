"""The CPU load harness measures isolated script runs without treating flakes as a gate."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-flake-rate-under-cpu-load-harness-")

import errno
import json
import os
from pathlib import Path
import resource
import signal
import subprocess
import sys
import tempfile
import time
import unittest


FLAKE_TEST_ROOT = Path(__file__).resolve().parent.parent
FLAKE_HARNESS_PATH = Path(os.environ.get(
    "FLAKE_HARNESS_UNDER_TEST", FLAKE_TEST_ROOT / "scripts" / "test" / "flake_rate_under_cpu_load.py",
))
FLAKE_FIXTURE_TOTAL = 6
FLAKE_FIXTURE_PARALLEL = 3
FLAKE_FIXTURE_BURNERS = 1
FLAKE_FIXTURE_PASS_SOURCE = "import os\nprint(os.environ['SPENDGUARD_HOME'])\n"
FLAKE_FIXTURE_FAIL_SOURCE = (
    "import os\n"
    "print(os.environ['SPENDGUARD_HOME'])\n"
    "if int(os.environ['FLAKE_RUN_INDEX']) % 2 == 0:\n"
    "    assert False, 'fixture failure'\n"
)
FLAKE_FIXTURE_FAILURE_LINE = 4
FLAKE_FD_SOFT_LIMIT = 64
FLAKE_FD_PARALLEL = 36
FLAKE_FD_SLEEP_SECONDS = 2
FLAKE_PROCESS_START_WAIT_SECONDS = 15
FLAKE_PROCESS_STOP_WAIT_SECONDS = 5
FLAKE_PROCESS_POLL_SECONDS = 0.05
FLAKE_LONG_RUNNING_SECONDS = 60


class FlakeRateUnderCpuLoadHarnessTest(unittest.TestCase):
    def test_flake_parallel_runs_fit_below_fd_limit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = root / "sleeping.py"
            fixture.write_text(f"import time\ntime.sleep({FLAKE_FD_SLEEP_SECONDS})\n")

            def lower_fd_limit():
                resource.setrlimit(resource.RLIMIT_NOFILE,
                                   (FLAKE_FD_SOFT_LIMIT, FLAKE_FD_SOFT_LIMIT))

            completed = subprocess.run(
                [sys.executable, str(FLAKE_HARNESS_PATH), "--test-file", str(fixture),
                 "--total", str(FLAKE_FD_PARALLEL), "--parallel", str(FLAKE_FD_PARALLEL),
                 "--out-dir", str(root / "output")],
                preexec_fn=lower_fd_limit, capture_output=True, text=True, check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            summary = json.loads((root / "output" / "summary.json").read_text())
            self.assertEqual(summary["passed"], FLAKE_FD_PARALLEL)

    def test_flake_source_import_and_interpreter_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source_root = root / "checkout"
            package = source_root / "src" / "spendguard"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text("")
            fixture = root / "imports.py"
            fixture.write_text("import spendguard\nprint(spendguard.__file__)\n")
            output = root / "output"
            command = [sys.executable, str(FLAKE_HARNESS_PATH), "--test-file", str(fixture),
                       "--out-dir", str(output), "--source-root", str(source_root),
                       "--python", sys.executable]
            completed = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            summary = json.loads((output / "summary.json").read_text())
            self.assertEqual(summary["imported_spendguard"], str((package / "__init__.py").resolve()))
            self.assertTrue(summary["import_matches_source"])
            self.assertEqual(summary["interpreter"], os.path.abspath(sys.executable))
            self.assertEqual(summary["parameters"]["pythonpath_root"], str(package.parent.resolve()))
            outside = root / "outside"
            outside_package = outside / "spendguard"
            outside_package.mkdir(parents=True)
            (outside_package / "__init__.py").write_text("")
            mismatch_output = root / "mismatch-output"
            mismatch_command = [str(mismatch_output) if part == str(output) else part
                                for part in command]
            completed = subprocess.run(mismatch_command + ["--pythonpath-root", str(outside)],
                                       capture_output=True, text=True, check=False)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            mismatch = json.loads((mismatch_output / "summary.json").read_text())
            self.assertFalse(mismatch["import_matches_source"])
            self.assertEqual(mismatch["imported_spendguard"],
                             str((outside_package / "__init__.py").resolve()))
            self.assertIn("WARNING: imported spendguard", completed.stdout)

    def test_flake_sigterm_stops_burner_and_child_group(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            marker = root / "child-pid"
            fixture_pid_marker = root / "fixture-pid"
            fixture = root / "long_running.py"
            fixture.write_text(
                "import os, pathlib, subprocess, sys, time\n"
                f"pathlib.Path({str(fixture_pid_marker)!r}).write_text(str(os.getpid()))\n"
                f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep({FLAKE_LONG_RUNNING_SECONDS})'])\n"
                f"pathlib.Path({str(marker)!r}).write_text(str(child.pid))\n"
                f"time.sleep({FLAKE_LONG_RUNNING_SECONDS})\n"
            )
            harness = subprocess.Popen(
                [sys.executable, str(FLAKE_HARNESS_PATH), "--test-file", str(fixture),
                 "--total", "1", "--burners", "1", "--out-dir", str(root / "output")],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                deadline = time.monotonic() + FLAKE_PROCESS_START_WAIT_SECONDS
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(FLAKE_PROCESS_POLL_SECONDS)
                self.assertTrue(marker.exists(), "fixture did not start")
                burners = json.loads((root / "output" / "burner_pids.json").read_text())
                self.assertTrue(burners)
                harness.send_signal(signal.SIGTERM)
                harness.communicate(timeout=FLAKE_PROCESS_STOP_WAIT_SECONDS)
                self.assertNotEqual(harness.returncode, 0)
                for pid in [*burners, int(fixture_pid_marker.read_text())]:
                    with self.assertRaises(OSError) as stopped:
                        os.kill(pid, 0)
                    self.assertEqual(stopped.exception.errno, errno.ESRCH)
                grandchild = int(marker.read_text())
                with self.assertRaises(OSError) as stopped:
                    os.kill(grandchild, 0)
                self.assertEqual(stopped.exception.errno, errno.ESRCH)
            finally:
                if harness.poll() is None:
                    harness.kill()
                    harness.communicate()

    def test_flake_measurement_isolated_and_cleanup(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for fixture_source, expected_failed in (
                (FLAKE_FIXTURE_PASS_SOURCE, 0),
                (FLAKE_FIXTURE_FAIL_SOURCE, FLAKE_FIXTURE_TOTAL // 2),
            ):
                fixture = root / f"fixture-{expected_failed}.py"
                fixture.write_text(fixture_source)
                out_dir = root / f"out-{expected_failed}"
                command = [sys.executable, str(FLAKE_HARNESS_PATH), "--test-file", str(fixture),
                     "--total", str(FLAKE_FIXTURE_TOTAL), "--parallel", str(FLAKE_FIXTURE_PARALLEL),
                     "--burners", str(FLAKE_FIXTURE_BURNERS), "--out-dir", str(out_dir),
                     "--python", sys.executable]
                if expected_failed == 0:
                    command.append("--keep-work")
                completed = subprocess.run(
                    command,
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                summary = json.loads((out_dir / "summary.json").read_text())
                rows = [json.loads(line) for line in (out_dir / "runs.jsonl").read_text().splitlines()]
                self.assertEqual(summary["total"], FLAKE_FIXTURE_TOTAL)
                self.assertEqual(summary["passed"], FLAKE_FIXTURE_TOTAL - expected_failed)
                self.assertEqual(summary["failed"], expected_failed)
                self.assertEqual(summary["timed_out"], 0)
                self.assertEqual(len(rows), FLAKE_FIXTURE_TOTAL)
                self.assertEqual(len({row["spendguard_home"] for row in rows}), FLAKE_FIXTURE_TOTAL)
                if expected_failed == 0:
                    seen_homes = {Path(row["spendguard_home"]).parent.joinpath("stdout")
                                  .read_text().strip() for row in rows}
                    self.assertEqual(seen_homes, {row["spendguard_home"] for row in rows})
                else:
                    self.assertFalse((out_dir / "work").exists())
                if expected_failed:
                    location = f"{fixture.resolve()}:{FLAKE_FIXTURE_FAILURE_LINE}"
                    self.assertEqual(summary["failures_by_location"], {location: expected_failed})
                    for row in rows:
                        if row["exit_code"]:
                            self.assertEqual(row["failure_location"], location)
                            self.assertIn("AssertionError", Path(row["stderr"]).read_text())
                for pid in summary["burner_pids"]:
                    with self.assertRaises(OSError) as stopped:
                        os.kill(pid, 0)
                    self.assertEqual(stopped.exception.errno, errno.ESRCH)

    def test_flake_compare_and_bad_argument_exit_codes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = root / "first.json"
            second = root / "second.json"
            first.write_text(json.dumps({"total": 2, "failed": 2}))
            second.write_text(json.dumps({"total": 2, "failed": 0}))
            compared = subprocess.run(
                [sys.executable, str(FLAKE_HARNESS_PATH), "--compare", str(first), str(second)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(compared.returncode, 0, compared.stderr)
            result = json.loads(compared.stdout)
            self.assertAlmostEqual(result["a_rate"], 1)
            self.assertAlmostEqual(result["b_rate"], 0)
            self.assertAlmostEqual(result["fisher_two_sided_p"], 1 / 3)
            missing = subprocess.run(
                [sys.executable, str(FLAKE_HARNESS_PATH), "--test-file", str(root / "missing.py"),
                 "--out-dir", str(root / "missing-out")],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(missing.returncode, 0)


if __name__ == "__main__":
    unittest.main()
