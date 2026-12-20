"""The lane probe CLI reports the result of the measurements it performed."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-lane-probe-exit-")

from unittest.mock import patch
from spendguard.platform import lanes


def test_lane_probe_cli_exit_status():
    success = {"lane": "fixture-success", "ok": True, "latency": 0, "causes": [{"kind": "ok"}]}
    failure = {"lane": "fixture-failure", "ok": False, "error": "probe failed", "causes": [{"kind": "failure"}]}
    skipped = {"lane": "fixture-skipped", "skipped": "disabled"}
    aborted = {"lane": "fixture-aborted", "ok": False, "error": "overall deadline exceeded", "causes": [{"kind": "unreviewed"}]}
    for rows, expected in (([failure], 2), ([skipped], 1), ([], 1),
                           ([success], 0), ([success, skipped], 0), ([success, failure], 2),
                           ([aborted], 1), ([success, aborted], 1), ([failure, aborted], 2)):
        with patch.object(lanes, "probe", return_value=rows), \
             patch.object(lanes, "lane_summary_lines", return_value=[]):
            assert lanes.main(["--probe"]) == expected
    with patch.object(lanes, "probe", return_value=[failure]), \
         patch.object(lanes, "lane_summary_lines", return_value=[]), \
         patch.object(lanes, "_run_lane_bulk_cli", return_value=0):
        assert lanes.main(["--probe", "--bulk"]) == 2


def test_lane_bulk_estimate_and_probe_failure_share_outcome():
    from spendguard import lane_balance
    failure = {"lane": "fixture", "ok": False, "error": "probe failed",
               "causes": [{"kind": "failure", "source": "probe", "reason": "probe failed"}]}
    with patch.object(lanes, "probe", return_value=[failure]), \
         patch.object(lanes, "lane_summary_lines", return_value=[]), \
         patch.object(lanes, "_read_lane_bulk_input", return_value="task"), \
         patch.object(lane_balance, "estimate_fan", return_value={"viable": False, "reason": "unavailable"}):
        assert lanes.main(["--probe", "--bulk", "intent", "--file", "input", "--estimate"]) == 2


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




def test_lane_probe_exception_preserves_other_lane_results():
    def scheduled(name, *args, **kwargs):
        if name == "broken":
            raise OSError("lane collection failed")
        return {"lane": name, "ok": True, "latency_s": 0, "timed_out": False}

    status = {"lanes": [{"lane": name, "enabled": True} for name in ("broken", "healthy")]}
    reasons = []
    with patch.object(lanes, "_lane_mods", return_value={"broken": object(), "healthy": object()}), \
         patch.object(lanes, "lanes_status", return_value=status), \
         patch.object(lanes, "_scheduled_lane_probe", side_effect=scheduled), \
         patch.object(lanes, "_record_probe"):
        rows = lanes.probe(record_reason=reasons.append)
    by_lane = {row["lane"]: row for row in rows}
    assert by_lane["healthy"]["ok"]
    assert not by_lane["broken"]["ok"]
    assert "OSError: lane collection failed" in by_lane["broken"]["error"]
    assert by_lane["broken"]["error"] in reasons


def test_lane_executor_import_exception_is_scoped():
    specs = {name: {"lane": name, "provider": name, "login": "login"} for name in ("broken", "healthy")}

    def load(spec):
        if spec["lane"] == "broken":
            raise OSError("executor import failed")
        return object()

    with patch.object(lanes.lane_registry, "all_lanes", return_value=list(specs)), \
         patch.object(lanes.lane_registry, "lane_spec", side_effect=specs.get), \
         patch.object(lanes, "_import_executor_module", side_effect=load), \
         patch.object(lanes, "_lane_auth", return_value="ok"):
        modules = lanes._lane_mods()
        rows = lanes.lanes_status()["lanes"]
    assert isinstance(modules["broken"], OSError)
    assert modules["healthy"] is not None
    assert "executor import failed" in rows[0]["auth"]
    assert rows[1]["auth"] == "ok"


def test_lane_command_failure_messages_return_nonzero():
    from spendguard import lane_balance, lane_queue

    with patch.object(lanes, "lane_summary_lines", return_value=[]), \
         patch.object(lane_queue, "purge", return_value={"error": "storage error"}), \
         patch.object(lane_queue, "migrate_from_ledger", return_value={"error": "storage error"}), \
         patch.object(lane_balance, "delegate", return_value={"error": "delegate error"}):
        for args in (["--purge"], ["--migrate-queue-db"], ["--delegate", "task"]):
            assert lanes.main(args) != 0, args


def test_lane_probe_timeout_distinguishes_target_and_collection_deadline():
    from contextlib import redirect_stdout
    from io import StringIO

    output = StringIO()
    row = {"lane": "timed-out", "ok": False, "timed_out": True, "error": "probe timed out",
           "causes": [{"kind": "unreviewed"}]}
    with patch.object(lanes, "probe", return_value=[row]), \
         patch.object(lanes, "lane_summary_lines", return_value=[]), \
         redirect_stdout(output):
        result = lanes.main(["--probe"])
    assert result == 1
    assert "probe timed out" in output.getvalue()


def test_lane_unsuccessful_operations_return_nonzero():
    from spendguard import lane_balance, lane_bandit

    with patch.object(lanes, "lane_summary_lines", return_value=[]), \
         patch.object(lanes, "_read_lane_bulk_input", return_value="task"), \
         patch.object(lane_balance, "estimate_fan", return_value={"viable": False}), \
         patch.object(lane_bandit, "run_bakeoff", return_value=None):
        for args in (["--bulk", "intent", "--file", "input", "--estimate"],
                     ["--bakeoff", "intent", "task"]):
            assert lanes.main(args) != 0, args


if __name__ == "__main__":
    test_lane_probe_cli_exit_status()
    test_lane_bulk_estimate_and_probe_failure_share_outcome()
    test_lane_probe_help_describes_exit_status()
    test_lane_bulk_refusal_takes_precedence_over_probe()
    test_lane_probe_exception_preserves_other_lane_results()
    test_lane_executor_import_exception_is_scoped()
    test_lane_command_failure_messages_return_nonzero()
    test_lane_probe_timeout_distinguishes_target_and_collection_deadline()
    test_lane_unsuccessful_operations_return_nonzero()
