"""Cancellation ownership, recovery and CAS conflict regressions."""
import json
import os
import subprocess
import sys
from unittest import mock

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home("sg-cancellation-claim-")
from _runner_budget_calibration import scaled_test_hang_guard_seconds  # noqa: E402
from spendguard.manage.token_operations import delegate_jobs, execution_journal  # noqa: E402

CANCELLATION_TEST_WORKER_CODE = "import sys; print('ready', flush=True); sys.stdin.read()"


def create_cancellation_claim_fixture():
    job = delegate_jobs.create_delegate_job(kind="agentic", task_fingerprint=__name__, cwd=os.getcwd(),
                                            provider=None, intent=None, dirty_before=set())
    return job, delegate_jobs._delegate_job_row(job)["execution_id"]


def assert_cancellation_claim_interleaving():
    with subprocess.Popen([sys.executable, "-c", CANCELLATION_TEST_WORKER_CODE], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True, start_new_session=True) as worker:
        try:
            assert worker.stdout.readline().strip() == "ready"
            job, execution = create_cancellation_claim_fixture()
            execution_journal.adopt_durable_execution_owner(execution, worker.pid)
            def recover_between_signal_and_terminal(*args, **kwargs):
                worker.terminate()
                worker.wait(timeout=scaled_test_hang_guard_seconds())
                assert execution_journal.recover_durable_execution(execution)["state"] == "cancelling"
                return True

            with mock.patch.object(delegate_jobs, "reap_process_group_bounded", recover_between_signal_and_terminal):
                assert delegate_jobs.cancel_delegate_job(job)["state"] == "killed"
        finally:
            if worker.poll() is None:
                worker.kill()
            worker.wait(timeout=scaled_test_hang_guard_seconds())


def assert_dead_cancellation_claim_recovered():
    _, execution = create_cancellation_claim_fixture()
    execution_journal.claim_durable_execution_cancellation(execution)
    with execution_journal._locked_durable_execution(execution) as directory:
        path = directory / execution_journal.EXECUTION_STATE_FILENAME
        record = json.loads(path.read_text())
        record["claimant_birth"] = -1
        execution_journal._write_durable_execution_state(directory, record)
    recovered = execution_journal.recover_durable_execution(execution)
    assert recovered["state"] == "lost"
    assert recovered["terminal_reason"] == execution_journal.EXECUTION_DEAD_CLAIM_REASON


def assert_terminal_cas_loser_reported():
    _, execution = create_cancellation_claim_fixture()
    execution_journal.claim_durable_execution_cancellation(execution)
    loser = execution_journal.terminalize_durable_execution(execution, "lost", expected_state="running")
    assert loser["cas_conflict"]["actual"] == "cancelling"
    assert execution_journal.recover_durable_execution(execution)["state"] == "cancelling"


assert_cancellation_claim_interleaving()
assert_dead_cancellation_claim_recovered()
assert_terminal_cas_loser_reported()
print("cancellation claim race: 3 contracts passed")
