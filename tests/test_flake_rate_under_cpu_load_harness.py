"""The CPU load harness measures isolated script runs without treating flakes as a gate."""

import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


FLAKE_TEST_ROOT = Path(__file__).resolve().parent.parent
FLAKE_HARNESS_PATH = FLAKE_TEST_ROOT / "scripts" / "test" / "flake_rate_under_cpu_load.py"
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


class FlakeRateUnderCpuLoadHarnessTest(unittest.TestCase):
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
