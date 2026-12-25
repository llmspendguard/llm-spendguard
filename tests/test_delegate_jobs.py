"""Offline durability, handoff, dedup, and compatibility contracts for delegate jobs."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-delegate-jobs-")
import contextlib
import datetime
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import uuid

TEST_SPENDGUARD_HOME = tempfile.mkdtemp(prefix="sg-delegate-jobs-")
os.environ["SPENDGUARD_HOME"] = TEST_SPENDGUARD_HOME
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from spendguard import delegate_jobs, delegate_router, mcp_server  # noqa: E402

delegate_jobs.config.HOME = pathlib.Path(TEST_SPENDGUARD_HOME)
failures = []
TEST_HANDOFF_WINDOW_S = 0.02
TEST_HANDOFF_POLL_S = 0.001
DELEGATE_JOB_COMPLETION_BASE_SECONDS = 1.0
DELEGATE_JOB_SCHEDULER_CUSHION = 30
TEST_WORKER_COMPLETION_WAIT_S = DELEGATE_JOB_COMPLETION_BASE_SECONDS * DELEGATE_JOB_SCHEDULER_CUSHION
TEST_STALE_AGE_DAYS = 1
TEST_BIRTH_MISMATCH_S = 3600.0
TEST_COLLECT_WAIT_TIMEOUT_S = 2.0
TEST_WORKER_EXIT_BOUND_S = 30


def check_delegate_job_contract(label, condition):
    passed = bool(condition)
    print(f"  [{'OK' if passed else 'FAIL'}] {label}")
    if not passed:
        failures.append(label)


print("-- durable store roundtrip preserves the whole authoritative payload --")
payload = {"status": "executed", "execution": {"text": "complete execution text"},
           "changed_files": ["src/one.py", "tests/test_one.py"],
           "receipt": {"plan": "fixture-plan", "est_value_basis": "full receipt fixture"},
           "classification": {"kind": "agentic"}, "saving": {"saved": 1}}
job_id = delegate_jobs.create_delegate_job(
    kind="agentic", task_fingerprint="roundtrip-fingerprint", cwd=os.getcwd(),
    provider="fixture-provider", intent="fixture-intent", dirty_before={"existing.py"})
delegate_jobs.finish_delegate_job(job_id, state="done", result_payload=payload)
check_delegate_job_contract("finished row reports done", delegate_jobs.read_delegate_job(job_id)["state"] == "done")
check_delegate_job_contract(
    "whole changed-files list and full receipt survive roundtrip",
    delegate_jobs.read_delegate_job_result(job_id) == {**payload, "state": "done"})

print("-- scalar terminal payload remains structured and collectible through the CLI --")


def check_scalar_terminal_delegate_result_contract():
    scalar_delegate_result_payload = "complete scalar delegate result"
    scalar_delegate_result_state = delegate_jobs.DELEGATE_JOB_KILLED_STATE
    scalar_delegate_result_job_id = delegate_jobs.create_delegate_job(
        kind="agentic", task_fingerprint="scalar-result-fingerprint", cwd=os.getcwd(),
        provider="fixture-provider", intent="fixture-intent", dirty_before=set())
    delegate_jobs.finish_delegate_job(
        scalar_delegate_result_job_id, state=scalar_delegate_result_state,
        result_payload=scalar_delegate_result_payload)
    scalar_delegate_result = delegate_jobs.read_delegate_job_result(scalar_delegate_result_job_id)
    scalar_delegate_result_stdout = io.StringIO()
    with contextlib.redirect_stdout(scalar_delegate_result_stdout):
        scalar_delegate_result_exit_code = delegate_router.delegate_cli(
            ["--collect", scalar_delegate_result_job_id])
    check_delegate_job_contract(
        "scalar terminal result is a state-bearing dict and remains collectible",
        isinstance(scalar_delegate_result, dict)
        and scalar_delegate_result["state"] == scalar_delegate_result_state
        and scalar_delegate_result["status"] == scalar_delegate_result_state
        and scalar_delegate_result["result"] == scalar_delegate_result_payload
        and scalar_delegate_result_exit_code == 0
        and json.loads(scalar_delegate_result_stdout.getvalue()) == scalar_delegate_result)


check_scalar_terminal_delegate_result_contract()

print("-- start returns before worker completion and another connection reads the result --")
thread_payload = {**payload, "execution": {"text": "thread-owned durable result"}}
worker_finished = threading.Event()
original_start_delegate_task = delegate_router.delegate_task
original_worktree_state = delegate_router._worktree_state
original_run_to_completion = delegate_router._run_delegate_job_to_completion
delegate_router.delegate_task = lambda *args, **kwargs: {
    "status": "estimate", "classification": {"kind": "agentic"},
    "estimate": {"plan": "fixture-provider", "model": "fixture-model"},
}
delegate_router._worktree_state = lambda cwd: ("fixture-status", set())


def finish_started_delegate_fixture(started_job_id, *args, **kwargs):
    delegate_jobs.finish_delegate_job(started_job_id, state="done", result_payload=thread_payload)
    worker_finished.set()


delegate_router._run_delegate_job_to_completion = finish_started_delegate_fixture
try:
    worker_job = delegate_router.start_delegate_job(
        "thread task", provider="fixture-provider", cwd=os.getcwd())
    worker_finished.wait(TEST_WORKER_COMPLETION_WAIT_S)
finally:
    delegate_router.delegate_task = original_start_delegate_task
    delegate_router._worktree_state = original_worktree_state
    delegate_router._run_delegate_job_to_completion = original_run_to_completion
check_delegate_job_contract(
    "start returned a handle and separate post-return read sees worker result",
    worker_job["state"] == "running"
    and delegate_jobs.read_delegate_job_result(worker_job["job_id"]) == {**thread_payload, "state": "done"})

print("-- running job status comes from executor liveness evidence, never from row age --")


def insert_delegate_liveness_fixture_row(fingerprint, execution_id):
    """Insert one stored-running delegate job row aged far past the global timeout."""
    aged_timestamp = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=TEST_STALE_AGE_DAYS)
    ).isoformat(timespec="seconds")
    job_id = uuid.uuid4().hex
    with delegate_jobs._open_delegate_jobs_connection() as connection:
        connection.execute(
            "INSERT INTO delegate_jobs(job_id,created_ts,updated_ts,state,kind,task_fingerprint,cwd,provider,"
            "intent,dirty_before,execution_id,owning_host) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, aged_timestamp, aged_timestamp, "running", "agentic", fingerprint, os.getcwd(),
             "fixture-provider", "fixture-intent", "[]", execution_id, delegate_jobs.socket.gethostname()))
    return job_id


def write_delegate_liveness_fixture_record(execution_id, job_id, record_fields):
    """Write one durable execution record by hand, without spawning an observer."""
    from spendguard.manage.token_operations import execution_journal
    directory = execution_journal._durable_execution_directory(execution_id)
    directory.mkdir(parents=True)
    (directory / execution_journal.EXECUTION_LOCK_FILENAME).touch()
    for filename in execution_journal.EXECUTION_PAYLOAD_FILENAMES.values():
        (directory / filename).touch()
    record = {"execution_id": execution_id, "state": "running",
              "metadata": {"job_id": job_id}, "exit_code": None, **record_fields}
    (directory / execution_journal.EXECUTION_STATE_FILENAME).write_text(json.dumps(record))


def write_delegate_liveness_fixture_job(fingerprint, record_fields):
    """Insert an aged stored-running row whose hand-written record carries the given identity."""
    execution_id = uuid.uuid4().hex
    job_id = insert_delegate_liveness_fixture_row(fingerprint, execution_id)
    write_delegate_liveness_fixture_record(execution_id, job_id, record_fields)
    return job_id


def start_delegate_liveness_fixture_worker():
    """Start one idle recorded worker process with a verifiable pid and birth time."""
    import psutil
    worker = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                              stdin=subprocess.PIPE, start_new_session=True)
    birth = psutil.Process(worker.pid).create_time()
    return worker, {"owner_pid": worker.pid, "owner_birth": birth,
                    "owner_psutil_version": psutil.__version__}


def stop_delegate_liveness_fixture_worker(worker):
    worker.kill()
    worker.wait(timeout=TEST_WORKER_EXIT_BOUND_S)


def check_stale_running_row_with_live_worker_stays_running():
    worker, identity = start_delegate_liveness_fixture_worker()
    try:
        job_id = write_delegate_liveness_fixture_job("liveness-live-worker-fingerprint", identity)
        status = delegate_jobs.read_delegate_job(job_id)
        result = delegate_jobs.read_delegate_job_result(job_id)
    finally:
        stop_delegate_liveness_fixture_worker(worker)
    check_delegate_job_contract(
        "aged running row with a proven-live recorded worker reports running",
        status["state"] == "running" and status["status"] == "running")
    check_delegate_job_contract(
        "aged running row result read with a proven-live recorded worker reports running",
        result["state"] == "running" and result["status"] == "running"
        and result["terminal_reason"] is None)


def check_stale_running_row_with_exited_worker_reports_restart_failure():
    worker, identity = start_delegate_liveness_fixture_worker()
    job_id = write_delegate_liveness_fixture_job("liveness-exited-worker-fingerprint", identity)
    stop_delegate_liveness_fixture_worker(worker)
    status = delegate_jobs.read_delegate_job(job_id)
    result = delegate_jobs.read_delegate_job_result(job_id)
    check_delegate_job_contract(
        "aged running row whose recorded worker exited reports the restart failure",
        status["state"] == "failed" and status["terminal_reason"] == "server-restart-unknown")
    check_delegate_job_contract(
        "result read of a running row whose recorded worker exited reports the restart failure",
        result["state"] == "failed" and result["terminal_reason"] == "server-restart-unknown")


def check_running_row_with_birth_mismatched_worker_reports_gone():
    worker, identity = start_delegate_liveness_fixture_worker()
    try:
        recycled_identity = {**identity, "owner_birth": identity["owner_birth"] + TEST_BIRTH_MISMATCH_S}
        job_id = write_delegate_liveness_fixture_job("liveness-recycled-pid-fingerprint", recycled_identity)
        status = delegate_jobs.read_delegate_job(job_id)
    finally:
        stop_delegate_liveness_fixture_worker(worker)
    check_delegate_job_contract(
        "recorded pid observed at a different birth time is treated as gone",
        status["state"] == "failed" and status["terminal_reason"] == "server-restart-unknown")


def check_running_row_without_liveness_evidence_reports_indeterminate():
    unknown_reason = getattr(delegate_jobs, "DELEGATE_JOB_EXECUTOR_LIVENESS_UNKNOWN_REASON",
                             "executor-liveness-undetermined")
    null_identity = {"owner_pid": None, "owner_birth": None, "owner_psutil_version": None}
    no_identity_job_id = write_delegate_liveness_fixture_job(
        "liveness-missing-fields-fingerprint", null_identity)
    no_identity_status = delegate_jobs.read_delegate_job(no_identity_job_id)
    no_identity_result = delegate_jobs.read_delegate_job_result(no_identity_job_id)
    check_delegate_job_contract(
        "record with a null executor identity reports indeterminate, never failed",
        no_identity_status["state"] == "indeterminate"
        and no_identity_status["terminal_reason"] == unknown_reason)
    check_delegate_job_contract(
        "result read of a record with a null executor identity reports indeterminate, never failed",
        no_identity_result["state"] == "indeterminate"
        and no_identity_result["terminal_reason"] == unknown_reason)
    missing_record_job_id = insert_delegate_liveness_fixture_row(
        "liveness-unreadable-record-fingerprint", uuid.uuid4().hex)
    try:
        missing_record_status = delegate_jobs.read_delegate_job(missing_record_job_id)
    except Exception as error:
        missing_record_status = {"state": "raised", "terminal_reason": type(error).__name__}
    check_delegate_job_contract(
        "unreadable execution record reports indeterminate rather than raising or failing",
        missing_record_status["state"] == "indeterminate"
        and missing_record_status["terminal_reason"] == unknown_reason)


def check_collect_wait_keeps_waiting_while_worker_lives():
    worker, identity = start_delegate_liveness_fixture_worker()
    try:
        job_id = write_delegate_liveness_fixture_job("liveness-collect-wait-fingerprint", identity)

        class DelegateLivenessProofClock:
            now = 0.0

            def monotonic(self):
                return self.now

            def sleep(self, seconds):
                self.now += seconds

        original_time = delegate_jobs.time
        delegate_jobs.time = DelegateLivenessProofClock()
        try:
            collect_stdout = io.StringIO()
            with contextlib.redirect_stdout(collect_stdout):
                collect_exit_code = delegate_router.delegate_cli(
                    ["--collect", job_id, "--wait", "--timeout-s", str(TEST_COLLECT_WAIT_TIMEOUT_S)])
        finally:
            delegate_jobs.time = original_time
        collected = json.loads(collect_stdout.getvalue())
    finally:
        stop_delegate_liveness_fixture_worker(worker)
    check_delegate_job_contract(
        "collect --wait keeps waiting on a proven-live worker instead of returning an early failure",
        collect_exit_code == 0 and collected.get("wait_timed_out") is True
        and collected.get("state") == "running" and "waiting_on" in collected)


def run_delegate_liveness_case(case):
    """Run one liveness proof case; a raised error fails that case without aborting the rest."""
    try:
        case()
    except Exception as error:
        check_delegate_job_contract(
            f"{case.__name__} reports a status instead of raising {type(error).__name__}", False)


run_delegate_liveness_case(check_stale_running_row_with_live_worker_stays_running)
run_delegate_liveness_case(check_stale_running_row_with_exited_worker_reports_restart_failure)
run_delegate_liveness_case(check_running_row_with_birth_mismatched_worker_reports_gone)
run_delegate_liveness_case(check_running_row_without_liveness_evidence_reports_indeterminate)
run_delegate_liveness_case(check_collect_wait_keeps_waiting_while_worker_lives)

print("-- bounded handoff returns inline when fast and a collectible handle when slow --")
original_handoff = delegate_router.DELEGATE_HANDOFF_AFTER_S
original_poll = delegate_router.DELEGATE_HANDOFF_POLL_S
delegate_router.DELEGATE_HANDOFF_AFTER_S = TEST_HANDOFF_WINDOW_S
delegate_router.DELEGATE_HANDOFF_POLL_S = TEST_HANDOFF_POLL_S
fast_job_id = delegate_jobs.create_delegate_job(
    kind="agentic", task_fingerprint="fast-fingerprint", cwd=os.getcwd(),
    provider="fixture-provider", intent="fixture-intent", dirty_before=set())
delegate_jobs.finish_delegate_job(fast_job_id, state="done", result_payload=payload)
check_delegate_job_contract(
    "fast completion returns unchanged inline shape",
    delegate_router.wait_for_delegate_job_handoff(fast_job_id) == {**payload, "state": "done"})
slow_job_id = delegate_jobs.create_delegate_job(
    kind="agentic", task_fingerprint="slow-fingerprint", cwd=os.getcwd(),
    provider="fixture-provider", intent="fixture-intent", dirty_before=set())
slow_handle = delegate_router.wait_for_delegate_job_handoff(slow_job_id)
check_delegate_job_contract(
    "slow completion returns running job handle and collect command",
    slow_handle["status"] == "running" and slow_handle["job_id"] == slow_job_id
    and slow_job_id in slow_handle["collect_with"])
delegate_jobs.finish_delegate_job(slow_job_id, state="done", result_payload=thread_payload)
check_delegate_job_contract(
    "MCP result collector returns the later terminal payload",
    mcp_server._tool_delegate_result({"job_id": slow_job_id}) == {**thread_payload, "state": "done"})
delegate_router.DELEGATE_HANDOFF_AFTER_S = original_handoff
delegate_router.DELEGATE_HANDOFF_POLL_S = original_poll

print("-- MCP deduplicates identical in-flight agentic submissions --")


def check_duplicate_submit_contract():
    original_classify = delegate_router.classify_task
    original_fingerprint = delegate_router.delegate_route_fingerprint
    original_start = delegate_router.start_delegate_job
    original_wait = delegate_router.wait_for_delegate_job_handoff
    start_calls = []
    delegate_router.classify_task = lambda *args, **kwargs: {"kind": "agentic"}
    delegate_router.delegate_route_fingerprint = lambda *args, **kwargs: "mcp-dedup-fingerprint"

    def start_mcp_delegate_fixture(*args, **kwargs):
        start_calls.append((args, kwargs))
        created_id = delegate_jobs.create_delegate_job(
            kind="agentic", task_fingerprint="mcp-dedup-fingerprint", cwd=kwargs["cwd"],
            provider="fixture-provider", intent="fixture-intent", dirty_before=set())
        return {"job_id": created_id, "state": "running"}

    delegate_router.start_delegate_job = start_mcp_delegate_fixture
    delegate_router.wait_for_delegate_job_handoff = lambda current_job_id: {"status": "running", "job_id": current_job_id}
    try:
        first = mcp_server._tool_delegate({"task": "same task", "execute": True, "cwd": os.getcwd()})
        second = mcp_server._tool_delegate({"task": "same task", "execute": True, "cwd": os.getcwd()})
    finally:
        delegate_router.classify_task = original_classify
        delegate_router.delegate_route_fingerprint = original_fingerprint
        delegate_router.start_delegate_job = original_start
        delegate_router.wait_for_delegate_job_handoff = original_wait
    check_delegate_job_contract(
        "duplicate submit returns one job id and starts executor once",
        first["job_id"] == second["job_id"] and len(start_calls) == 1)


check_duplicate_submit_contract()

print("-- dry-run and non-agentic execute remain synchronous and create no jobs --")


def check_synchronous_delegate_contract():
    original_delegate_task = delegate_router.delegate_task
    original_classify = delegate_router.classify_task
    sync_calls = []

    def synchronous_delegate_fixture(task, **kwargs):
        sync_calls.append((task, kwargs))
        return {"status": "executed" if kwargs["execute"] else "estimate", "classification": {"kind": "oneshot"}}

    delegate_router.delegate_task = synchronous_delegate_fixture
    delegate_router.classify_task = lambda *args, **kwargs: {"kind": "oneshot"}
    try:
        dry_result = mcp_server._tool_delegate({"task": "dry", "execute": False})
        oneshot_result = mcp_server._tool_delegate({"task": "oneshot", "execute": True})
    finally:
        delegate_router.delegate_task = original_delegate_task
        delegate_router.classify_task = original_classify
    check_delegate_job_contract(
        "dry-run estimate and non-agentic execution retain inline status shapes",
        dry_result["status"] == "estimate" and oneshot_result["status"] == "executed"
        and [call[1]["execute"] for call in sync_calls] == [False, True])


check_synchronous_delegate_contract()

print("-- a successful execution ends done however long its answer, complete on every reader --")


def run_delegate_job_with_executor(executor_payload):
    """Settle one job through the real worker path with a stand-in executor result."""
    from spendguard.store.reference_data import lane_registry as executor_lane_registry
    agentic_plan = next(spec["lane"] for spec in executor_lane_registry.LANES if spec.get("agentic"))
    executor_job_id = delegate_jobs.create_delegate_job(
        kind="agentic", task_fingerprint=f"executor-result-{uuid.uuid4().hex}", cwd=os.getcwd(),
        provider=agentic_plan, intent="fixture-intent", dirty_before=set())
    original_route = delegate_router._route_agentic
    original_ratio = delegate_router._measured_claude_overage_ratio
    original_cost = delegate_router.pricing.realtime_cost
    original_decision = delegate_router.guard.record_decision
    original_saving = delegate_router.guard.record_saving
    original_reclaim = delegate_router._schedule_terminal_delegate_workspace_reclaim
    delegate_router._route_agentic = lambda *args, **kwargs: executor_payload
    delegate_router._measured_claude_overage_ratio = lambda: None
    delegate_router.pricing.realtime_cost = lambda *args, **kwargs: 0
    delegate_router.guard.record_decision = lambda **kwargs: None
    delegate_router.guard.record_saving = lambda *args: None
    delegate_router._schedule_terminal_delegate_workspace_reclaim = lambda execution: None
    try:
        delegate_router._run_delegate_job_to_completion(
            executor_job_id, agentic_plan, "executor result task", None, None, os.getcwd(), set(),
            result={"status": "estimate"}, classification={"kind": "agentic", "why": "fixture"},
            estimate={"plan": agentic_plan, "model": agentic_plan, "input_tokens": 1, "output_tokens": 1},
            intent="fixture-intent")
    finally:
        delegate_router._route_agentic = original_route
        delegate_router._measured_claude_overage_ratio = original_ratio
        delegate_router.pricing.realtime_cost = original_cost
        delegate_router.guard.record_decision = original_decision
        delegate_router.guard.record_saving = original_saving
        delegate_router._schedule_terminal_delegate_workspace_reclaim = original_reclaim
    return executor_job_id


def collect_executor_job_through_cli(job_id, extra_args):
    collect_stdout = io.StringIO()
    with contextlib.redirect_stdout(collect_stdout):
        exit_code = delegate_router.delegate_cli(["--collect", job_id, *extra_args])
    return exit_code, json.loads(collect_stdout.getvalue())


def check_successful_long_answer_is_done_and_complete_on_every_reader():
    answer_line_limit = delegate_router._delegate_result_line_limit()
    for label, line_count in (("just over the declared limit", answer_line_limit + 1),
                              ("far over the declared limit", answer_line_limit * 10)):
        answer_text = "\n".join(f"{label} line {index}" for index in range(line_count))
        answer_job_id = run_delegate_job_with_executor(
            {"text": answer_text, "execution_started": True, "turn_completion": "completed"})
        answer_status = delegate_jobs.read_delegate_job(answer_job_id)
        answer_result = delegate_jobs.read_delegate_job_result(answer_job_id)
        collect_exit, collected = collect_executor_job_through_cli(answer_job_id, [])
        wait_exit, waited = collect_executor_job_through_cli(answer_job_id, ["--wait"])
        mcp_status = mcp_server._tool_delegate_status({"job_id": answer_job_id})
        mcp_result = mcp_server._tool_delegate_result({"job_id": answer_job_id})
        check_delegate_job_contract(
            f"successful answer {label} ends done with the complete text on every reader",
            answer_status["state"] == "done" and answer_status["status"] == "done"
            and answer_result["state"] == "done" and answer_result["execution"]["text"] == answer_text
            and collect_exit == 0 and collected["state"] == "done"
            and collected["execution"]["text"] == answer_text
            and wait_exit == 0 and waited["state"] == "done"
            and waited["execution"]["text"] == answer_text
            and mcp_status["state"] == "done" and mcp_status["status"] == "done"
            and mcp_result["state"] == "done" and mcp_result["execution"]["text"] == answer_text)


def check_refused_execution_still_ends_failed_with_named_reason():
    refused_payload = {"error": "executor refused fixture"}
    refused_job_id = run_delegate_job_with_executor(refused_payload)
    refused_status = delegate_jobs.read_delegate_job(refused_job_id)
    refused_result = delegate_jobs.read_delegate_job_result(refused_job_id)
    check_delegate_job_contract(
        "refused execution still ends failed with the named reason and its evidence",
        refused_status["state"] == "failed"
        and refused_status["terminal_reason"] == delegate_jobs.DELEGATE_EXECUTION_REFUSED
        and refused_result["state"] == "failed"
        and refused_result["terminal_reason"] == delegate_jobs.DELEGATE_EXECUTION_REFUSED
        and refused_result["execution"] == refused_payload)


check_successful_long_answer_is_done_and_complete_on_every_reader()
check_refused_execution_still_ends_failed_with_named_reason()

print("-- cold and unreadable delegate stores remain distinguishable --")
original_database_path = delegate_jobs.delegate_jobs_database_path
original_readonly_connection = delegate_jobs._open_delegate_jobs_readonly_connection
with tempfile.TemporaryDirectory(prefix="sg-delegate-jobs-cold-") as cold_store_directory:
    cold_store_path = pathlib.Path(cold_store_directory) / delegate_jobs.DELEGATE_JOBS_DATABASE_FILENAME
    delegate_jobs.delegate_jobs_database_path = lambda: cold_store_path
    try:
        cold_store_status = delegate_jobs.read_delegate_job("cold-store-job")
        cold_store_inflight = delegate_jobs.find_inflight_delegate_job("cold-store-fingerprint", cold_store_directory)
    finally:
        delegate_jobs.delegate_jobs_database_path = original_database_path
check_delegate_job_contract(
    "cold store reports not-found rather than indeterminate",
    cold_store_status == {"error": "not-found", "job_id": "cold-store-job"})
check_delegate_job_contract(
    "cold store has no in-flight delegate job",
    cold_store_inflight is None)

with tempfile.TemporaryDirectory(prefix="sg-delegate-jobs-unreadable-") as unreadable_store_directory:
    unreadable_store_path = pathlib.Path(unreadable_store_directory) / delegate_jobs.DELEGATE_JOBS_DATABASE_FILENAME
    unreadable_store_path.touch()
    delegate_jobs.delegate_jobs_database_path = lambda: unreadable_store_path
    delegate_jobs._open_delegate_jobs_readonly_connection = lambda: (_ for _ in ()).throw(
        delegate_jobs.sqlite3.OperationalError("unreadable delegate-jobs fixture"))
    try:
        unreadable_store_status = delegate_jobs.read_delegate_job("unreadable-store-job")
        unreadable_store_result = delegate_jobs.read_delegate_job_result("unreadable-store-job")
        try:
            delegate_jobs.find_inflight_delegate_job("unreadable-store-fingerprint", unreadable_store_directory)
        except delegate_jobs.DelegateJobStoreUnreadable:
            unreadable_store_dedup_failed_closed = True
        else:
            unreadable_store_dedup_failed_closed = False
    finally:
        delegate_jobs.delegate_jobs_database_path = original_database_path
        delegate_jobs._open_delegate_jobs_readonly_connection = original_readonly_connection
check_delegate_job_contract(
    "unreadable store status is indeterminate with named reason",
    unreadable_store_status["state"] == "indeterminate"
    and unreadable_store_status["terminal_reason"] == delegate_jobs.DELEGATE_JOB_STORE_UNREADABLE_REASON)
check_delegate_job_contract(
    "unreadable store result is indeterminate with named reason",
    unreadable_store_result["status"] == "indeterminate"
    and unreadable_store_result["terminal_reason"] == delegate_jobs.DELEGATE_JOB_STORE_UNREADABLE_REASON)
check_delegate_job_contract(
    "dedup raises and fails closed when delegate store is unreadable",
    unreadable_store_dedup_failed_closed)

if failures:
    raise SystemExit(f"delegate job contract failures: {json.dumps(failures)}")
print("delegate job contracts: all checks passed")
