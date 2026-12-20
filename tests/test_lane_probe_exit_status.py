"""The lane probe CLI reports the result of the measurements it performed."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-lane-probe-exit-")

from unittest.mock import patch
from spendguard.platform import lanes


def test_lane_probe_cli_exit_status():
    success = {"lane": "fixture-success", "ok": True, "latency": 0}
    failure = {"lane": "fixture-failure", "ok": False, "error": "probe failed"}
    skipped = {"lane": "fixture-skipped", "skipped": "disabled"}
    aborted = {"lane": "fixture-aborted", "ok": False, "error": "overall deadline exceeded"}
    for rows, expected in (([failure], 2), ([skipped], 1), ([], 1),
                           ([success], 0), ([success, skipped], 0), ([success, failure], 2),
                           ([aborted], 1), ([success, aborted], 1), ([failure, aborted], 1)):
        with patch.object(lanes, "probe", return_value=rows), \
             patch.object(lanes, "lane_summary_lines", return_value=[]):
            assert lanes.main(["--probe"]) == expected
    with patch.object(lanes, "probe", return_value=[failure]), \
         patch.object(lanes, "lane_summary_lines", return_value=[]), \
         patch.object(lanes, "_run_lane_bulk_cli", return_value=0):
        assert lanes.main(["--probe", "--bulk"]) == 2


def test_lane_probe_help_describes_exit_status():
    import subprocess
    import sys
    result = subprocess.run([sys.executable, "-m", "spendguard", "lanes", "--help"],
                            capture_output=True, text=True, check=True)
    help_text = " ".join(result.stdout.split())
    assert "Probe exit: 0 healthy, 1 unreviewed" in help_text
    assert "2 measured failure" in help_text


def test_lane_bulk_refusal_takes_precedence_over_probe():
    skipped = {"lane": "fixture-skipped", "skipped": "disabled"}
    with patch.object(lanes, "probe", return_value=[skipped]), \
         patch.object(lanes, "lane_summary_lines", return_value=[]), \
         patch.object(lanes, "_run_lane_bulk_cli", return_value=27):
        assert lanes.main(["--probe", "--bulk"]) == 27


if __name__ == "__main__":
    test_lane_probe_cli_exit_status()
    test_lane_probe_help_describes_exit_status()
    test_lane_bulk_refusal_takes_precedence_over_probe()
