"""Offline reproduction of immutable terminals and recovery after an owner dies."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-delegate-job-terminal-durability-")
import os
import json
import select
from pathlib import Path
import subprocess
import sys
import psutil
from _runner_budget_calibration import effective_runner_budget_scale

JOB_DURABILITY_ROOT = Path(align_test_startup_home("sg-job-terminal-"))
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from spendguard import delegate_jobs  # noqa: E402
from spendguard import execution_journal  # noqa: E402

JOB_DURABILITY_WAIT_S = 10
JOB_DURABILITY_CHILD_CODE = "import sys; sys.stdout.write('ready\\n'); sys.stdout.flush(); sys.stdin.read()"


def reproduce_delegate_job_terminal_immutable():
    terminal_job = delegate_jobs.create_delegate_job(
        kind="agentic", task_fingerprint="immutable", cwd=os.getcwd(), provider=None,
        intent=None, dirty_before=set())
    first_payload = {"status": "executed", "execution": {"text": "original complete output"},
                     "receipt": {"source": "offline-fixture"}}
    delegate_jobs.finish_delegate_job(terminal_job, state="done", result_payload=first_payload)
    delegate_jobs.finish_delegate_job(terminal_job, state="failed", result_payload={"error": "late finalizer"})
    assert delegate_jobs.read_delegate_job_result(terminal_job) == {**first_payload, "state": "done"}


def reproduce_delegate_job_dead_owner_terminal(journal_completed=False):
    with subprocess.Popen([sys.executable, "-c", JOB_DURABILITY_CHILD_CODE],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as owner:
        try:
            ready, _, _ = select.select([owner.stdout], [], [], JOB_DURABILITY_WAIT_S * effective_runner_budget_scale())
            assert ready, "owner did not signal readiness"
            assert owner.stdout.readline().strip() == "ready"
            killed_job = delegate_jobs.create_delegate_job(
                kind="agentic", task_fingerprint="dead-owner", cwd=os.getcwd(), provider=None,
                intent=None, dirty_before=set(), owner_pid=owner.pid)
            execution_id = delegate_jobs._delegate_job_row(killed_job)["execution_id"]
            state_path = execution_journal._durable_execution_directory(execution_id) / execution_journal.EXECUTION_STATE_FILENAME
            observer_state = json.loads(state_path.read_text())
            observer = psutil.Process(observer_state["observer_pid"])
            assert observer.create_time() == observer_state["observer_birth"]
            if journal_completed:
                from spendguard.execution_journal import terminalize_durable_execution
                terminalize_durable_execution(execution_id,
                                             "success", exit_code=0, result={
                                                 "text": "completed before owner died", "turn_completion": "completed"})
        finally:
            owner.kill()
            owner.wait(timeout=JOB_DURABILITY_WAIT_S)
    observer.wait(timeout=JOB_DURABILITY_WAIT_S * effective_runner_budget_scale())
    assert delegate_jobs._delegate_job_row(killed_job)["state"] != "running", "watchdog left an orphan running job"
    recovered_job = delegate_jobs.recover_delegate_job_execution(killed_job)
    expected_state = "done" if journal_completed else "lost"
    assert recovered_job["state"] == expected_state
    assert delegate_jobs.read_delegate_job(killed_job)["state"] == expected_state
    if journal_completed:
        recovered_result = delegate_jobs.read_delegate_job_result(killed_job)
        assert recovered_result["execution"]["text"] == "completed before owner died"
        assert recovered_result["receipt"]["status"] == "unavailable"
    assert delegate_jobs.find_inflight_delegate_job("dead-owner", os.getcwd()) is None


reproduce_delegate_job_terminal_immutable()
reproduce_delegate_job_dead_owner_terminal()
reproduce_delegate_job_dead_owner_terminal(journal_completed=True)
print("delegate job terminal durability: all checks passed")
