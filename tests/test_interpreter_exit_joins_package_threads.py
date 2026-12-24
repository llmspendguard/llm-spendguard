"""Package-started threads must be stopped and joined before the interpreter finalizes.

A daemon thread still waking from a timed wait during Py_FinalizeEx touches
interpreter state that is already freed (segfault at a small fixed address). Each
case runs a child probe that starts one package thread through the package's own
code path (never the thread target directly), exits normally, and reports — from an
exit hook that runs after every package hook — the threads still alive, with full
stacks so unnamed package threads are visible through their package frames. The
parent asserts none are package-started AND that no exit hook raised (CPython
prints "Exception ignored in atexit callback" and keeps exit code 0, so only the
stderr text exposes it). Scenarios block their worker on the module's stop signal
(a never-set local event on pre-fix code), so no case depends on machine speed.

A second group of cases drives every stop function directly through the five
thread states it must survive without raising: never created, created but not
started (joining a never-started thread raises RuntimeError), running, already
finished, and called twice.

A third group covers the owners whose exit hooks were still private atexit
registrations (the warm kimi daemon, the grok leader pool, and the consumer
registration wait): the child scenarios prove each stop now runs inside the
coordinator's phase order — against a ledger close registered in the opposite
order, with the coordinator driven directly so no case depends on atexit
sequencing — and the in-process cases prove a submit that arrives after the
exit stop is refused with a recorded reason rather than run unowned.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-interpreter-exit-joins-package-threads-")

import os
import subprocess
import sys
import threading
from pathlib import Path

from _runner_budget_calibration import measure_isolated_runner_budget_scale

_, runner_budget_scale = measure_isolated_runner_budget_scale()

REPO_ROOT = Path(__file__).resolve().parent.parent
EXIT_THREAD_PROBE_CHILD = Path(__file__).with_name("_interpreter_exit_thread_probe_child.py")
EXIT_THREAD_PROBE_SENTINEL = "EXIT-THREAD-PROBE-COMPLETE"
EXIT_THREAD_ALIVE_REPORT_PREFIX = "ALIVE-THREAD "
# Watchdog only: the verdict comes from the child's exit-hook report, never from timing.
EXIT_THREAD_CHILD_WATCHDOG_S = 120
PACKAGE_THREAD_NAME_PREFIX = "spendguard"
PACKAGE_SOURCE_DIRECTORY_MARKER = f"{os.sep}spendguard{os.sep}"
# CPython prints this for a raising atexit callback and still exits 0.
EXIT_HOOK_ERROR_MARKER = "Exception ignored in atexit callback"
BLOCKED_WORKER_GRACE_RETURN_MARKER = "BLOCKED-WORKER-EXIT-HOOK-RETURNED"
BLOCKED_WORKER_GRACE_SCENARIO = "blocked-worker-shared-grace"
EXIT_GRACE_LAZY_RESOLVED_MARKER = "EXIT-GRACE-LAZY-RESOLVED"
GRACE_WITHOUT_CONFIG_IMPORT_SCENARIO = "grace-without-config-import"
SCENARIO_REQUIRED_MARKERS = {
    BLOCKED_WORKER_GRACE_SCENARIO: BLOCKED_WORKER_GRACE_RETURN_MARKER,
    GRACE_WITHOUT_CONFIG_IMPORT_SCENARIO: EXIT_GRACE_LAZY_RESOLVED_MARKER,
}


def run_exit_thread_probe(scenario=None):
    """Run the child probe (optionally one scenario) and assert no package thread survives exit."""
    import tempfile
    environment = dict(os.environ)
    python_path = [str(REPO_ROOT / "src"), str(REPO_ROOT / "tests")]
    if environment.get("PYTHONPATH"):
        python_path.append(environment["PYTHONPATH"])
    environment["PYTHONPATH"] = os.pathsep.join(python_path)
    scenario_home = None
    if scenario is not None:
        # Each scenario child gets its own fresh SPENDGUARD_HOME (and with it its own
        # configuration): a grace one scenario writes to config.json must never be
        # inherited by a later scenario sharing the harness home. The fresh home is a
        # sibling of the harness home with a short name so paths derived from it
        # (the broker's AF_UNIX socket) stay within the harness's length budget.
        home_parent = os.path.dirname(environment.get("SPENDGUARD_HOME", "") or "") or None
        scenario_home = tempfile.TemporaryDirectory(prefix="sg-", dir=home_parent)
        environment["SPENDGUARD_HOME"] = scenario_home.name
    if scenario == GRACE_WITHOUT_CONFIG_IMPORT_SCENARIO:
        # Keep the venv's own gate hook from pre-importing the package (and with it
        # configuration) before the scenario's worker starts.
        environment["GATE_DISABLE"] = "1"
    command = [sys.executable, str(EXIT_THREAD_PROBE_CHILD)]
    if scenario is not None:
        command.append(scenario)
    try:
        completed = subprocess.run(
            command, cwd=REPO_ROOT, env=environment, capture_output=True, text=True,
            timeout=EXIT_THREAD_CHILD_WATCHDOG_S * runner_budget_scale)
    except subprocess.TimeoutExpired as error:
        raise AssertionError(f"exit-thread probe child exceeded its watchdog (scenario={scenario})") from error
    finally:
        if scenario_home is not None:
            scenario_home.cleanup()
    assert completed.returncode == 0, (completed.stdout, completed.stderr)
    assert EXIT_THREAD_PROBE_SENTINEL in completed.stderr, completed.stderr
    if scenario in SCENARIO_REQUIRED_MARKERS:
        assert SCENARIO_REQUIRED_MARKERS[scenario] in completed.stderr, completed.stderr
    exit_hook_errors = [line for line in completed.stderr.splitlines()
                        if EXIT_HOOK_ERROR_MARKER in line]
    assert not exit_hook_errors, (scenario, exit_hook_errors, completed.stderr)
    alive_reports = [line for line in completed.stderr.splitlines()
                     if line.startswith(EXIT_THREAD_ALIVE_REPORT_PREFIX)]
    package_threads = [line for line in alive_reports
                       if f"name='{PACKAGE_THREAD_NAME_PREFIX}" in line
                       or PACKAGE_SOURCE_DIRECTORY_MARKER in line]
    assert not package_threads, (package_threads, completed.stderr)


def finish_thread(target, name="exit-state-probe-finished"):
    """Return an already-finished started thread (the stop must re-join it cleanly)."""
    thread = threading.Thread(target=target, name=name, daemon=True)
    thread.start()
    thread.join()
    return thread


def run_blocked_until(gate, name="exit-state-probe-blocked"):
    """Return a running thread blocked on the module's stop signal (the stop must release and join it)."""
    thread = threading.Thread(target=gate.wait, name=name, daemon=True)
    thread.start()
    return thread



def test_interpreter_exit_joins_package_threads():
    run_exit_thread_probe()


def test_exit_joins_emit_worker():
    run_exit_thread_probe("emit-worker")


def test_exit_joins_ledger_pool_reaper():
    run_exit_thread_probe("ledger-pool-reaper")


def test_exit_joins_mcp_deadletter_worker():
    run_exit_thread_probe("mcp-deadletter-worker")


def test_exit_joins_storm_planner():
    run_exit_thread_probe("storm-planner")


def test_exit_joins_settlement_callback_executor():
    run_exit_thread_probe("settlement-callback-executor")


def test_exit_joins_health_sweep_setup_worker():
    run_exit_thread_probe("health-sweep-setup-worker")


def test_exit_joins_zero_billable_worker():
    run_exit_thread_probe("zero-billable-worker")


def test_exit_joins_mcp_health_operation_thread():
    run_exit_thread_probe("mcp-health-operation-thread")


def test_exit_joins_codex_prewarm_thread():
    run_exit_thread_probe("codex-prewarm-thread")


def test_exit_joins_codex_broker_serve_waiter():
    run_exit_thread_probe("codex-broker-serve-waiter")


def test_exit_joins_snapshot_verifier_waiter():
    run_exit_thread_probe("snapshot-verifier-waiter")


def test_exit_hook_clean_when_sweep_worker_never_started():
    """A worker registered but never started (start patched out) must not trip any exit hook."""
    run_exit_thread_probe("health-sweep-setup-never-started")


def test_blocked_worker_exit_hook_returns_within_shared_grace():
    run_exit_thread_probe("blocked-worker-shared-grace")


def test_deadletter_replay_precedes_ledger_close_registered_later():
    run_exit_thread_probe("deadletter-before-late-ledger-close")


def test_kimi_daemon_stops_before_late_ledger_close():
    run_exit_thread_probe("kimi-daemon-before-late-ledger-close")


def test_grok_leader_pool_reaps_before_late_ledger_close():
    run_exit_thread_probe("grok-leader-pool-before-late-ledger-close")


def test_consumer_registration_wait_follows_ledger_close():
    run_exit_thread_probe("consumer-registration-after-ledger-close")


def test_fork_child_restarts_threads_with_parent_active():
    run_exit_thread_probe("fork-parent-active")


def test_fork_child_restarts_threads_with_parent_stopped():
    run_exit_thread_probe("fork-parent-stopped")


def test_reaper_join_removal_fails_exit_proof():
    run_exit_thread_probe("reaper-join-mutation-guard")


def assert_stop_joins_busy_thread(stop, worker, signalled, release):
    """Drive stop() while worker sits in test-held work past the stop's own signal.

    The worker leaves its work only when the test releases it AFTER the stop's signal
    arrived, so a stop that returns early can only have dropped its join: the aliveness
    sampled at the moment the stop returns is then True and the assert below fails.
    Watchdogs only guard a hang; the verdict never depends on machine speed.
    """
    outcome = {}

    def run_stop_and_observe():
        stop()
        outcome["alive_at_return"] = worker.is_alive()

    stopper = threading.Thread(target=run_stop_and_observe, name="exit-join-probe-stopper", daemon=True)
    stopper.start()
    assert signalled.wait(EXIT_THREAD_CHILD_WATCHDOG_S * runner_budget_scale)
    release.set()
    stopper.join(EXIT_THREAD_CHILD_WATCHDOG_S * runner_budget_scale)
    assert not stopper.is_alive()
    assert outcome["alive_at_return"] is False


def test_exit_stop_joins_busy_emit_worker():
    from spendguard.egress import emit
    import queue
    saved = (emit._worker, emit._q)
    signalled = threading.Event()
    release = threading.Event()
    try:
        queue_ = queue.Queue()

        def busy_drain():
            queue_.get()   # the stop's sentinel
            signalled.set()
            release.wait()

        worker = threading.Thread(target=busy_drain, name="exit-join-probe-emit", daemon=True)
        worker.start()
        emit._worker, emit._q = worker, queue_
        assert_stop_joins_busy_thread(emit.stop_emit_worker, worker, signalled, release)
    finally:
        release.set()
        emit._worker, emit._q = saved


def test_exit_stop_joins_busy_mcp_deadletter_worker():
    from spendguard.interface import mcp_fd_lifecycle
    saved_worker = mcp_fd_lifecycle._mcp_deadletter_worker
    signalled = threading.Event()
    release = threading.Event()
    try:
        mcp_fd_lifecycle._mcp_deadletter_stop.clear()

        def busy_drain():
            mcp_fd_lifecycle._mcp_deadletter_stop.wait()
            signalled.set()
            release.wait()

        worker = threading.Thread(target=busy_drain, name="exit-join-probe-deadletter", daemon=True)
        worker.start()
        mcp_fd_lifecycle._mcp_deadletter_worker = worker
        assert_stop_joins_busy_thread(mcp_fd_lifecycle.stop_mcp_deadletter_worker, worker, signalled, release)
    finally:
        release.set()
        mcp_fd_lifecycle._mcp_deadletter_worker = saved_worker
        mcp_fd_lifecycle._mcp_deadletter_stop.clear()


def test_exit_stop_joins_busy_zero_billable_worker():
    from spendguard.manage.admission import escalation_ladder
    signalled = threading.Event()
    release = threading.Event()
    try:
        escalation_ladder._ZERO_BILLABLE_STOP.clear()

        def busy_work():
            escalation_ladder._ZERO_BILLABLE_STOP.wait()
            signalled.set()
            release.wait()

        worker = threading.Thread(target=busy_work, name="exit-join-probe-zero-billable", daemon=True)
        worker.start()
        with escalation_ladder._zero_billable_workers_lock:
            escalation_ladder._zero_billable_workers.add(worker)
        assert_stop_joins_busy_thread(escalation_ladder.stop_zero_billable_workers, worker, signalled, release)
    finally:
        release.set()
        with escalation_ladder._zero_billable_workers_lock:
            escalation_ladder._zero_billable_workers.discard(worker)
        escalation_ladder._ZERO_BILLABLE_STOP.clear()


def test_exit_stop_joins_busy_health_sweep_setup_worker():
    from spendguard.analyze.measurement import reliability
    saved = list(reliability._health_sweep_setup_threads)
    signalled = threading.Event()
    release = threading.Event()
    try:
        reliability._HEALTH_SWEEP_SETUP_STOP.clear()

        def busy_setup():
            reliability._HEALTH_SWEEP_SETUP_STOP.wait()
            signalled.set()
            release.wait()

        worker = threading.Thread(target=busy_setup, name="exit-join-probe-sweep-setup", daemon=True)
        worker.start()
        reliability._health_sweep_setup_threads[:] = [worker]
        assert_stop_joins_busy_thread(reliability.stop_health_sweep_setup_worker, worker, signalled, release)
    finally:
        release.set()
        reliability._health_sweep_setup_threads[:] = saved
        reliability._HEALTH_SWEEP_SETUP_STOP.clear()


def test_exit_stop_joins_busy_mcp_health_operation_thread():
    from spendguard.interface import mcp_server
    saved = (mcp_server._mcp_health_operation_thread, mcp_server._mcp_health_operation_stop,
             list(mcp_server._mcp_health_operation_threads))
    signalled = threading.Event()
    release = threading.Event()
    try:
        gate = threading.Event()
        mcp_server._mcp_health_operation_stop = gate

        def busy_health():
            gate.wait()
            signalled.set()
            release.wait()

        worker = threading.Thread(target=busy_health, name="exit-join-probe-health", daemon=True)
        worker.start()
        mcp_server._mcp_health_operation_thread = worker
        mcp_server._mcp_health_operation_threads[:] = [worker]
        assert_stop_joins_busy_thread(mcp_server.stop_mcp_health_operation_thread, worker, signalled, release)
    finally:
        release.set()
        mcp_server._mcp_health_operation_thread, mcp_server._mcp_health_operation_stop = saved[0], saved[1]
        mcp_server._mcp_health_operation_threads[:] = saved[2]


def test_exit_stop_joins_busy_codex_prewarm_thread():
    from spendguard.interface import mcp_server
    saved = (mcp_server._codex_prewarm_thread, mcp_server._codex_prewarm_stop)
    signalled = threading.Event()
    release = threading.Event()
    try:
        gate = threading.Event()
        mcp_server._codex_prewarm_stop = gate

        def busy_prewarm():
            gate.wait()
            signalled.set()
            release.wait()

        worker = threading.Thread(target=busy_prewarm, name="exit-join-probe-prewarm", daemon=True)
        worker.start()
        mcp_server._codex_prewarm_thread = worker
        assert_stop_joins_busy_thread(mcp_server.stop_codex_prewarm_thread, worker, signalled, release)
    finally:
        release.set()
        mcp_server._codex_prewarm_thread, mcp_server._codex_prewarm_stop = saved


def test_exit_stop_joins_busy_settlement_callback():
    from spendguard.manage.routing import lane_balance
    executor = lane_balance._SettlementCallbackExecutor()
    signalled = threading.Event()
    release = threading.Event()
    entered = threading.Event()
    try:
        def busy_callback():
            entered.set()
            executor._stopping.wait()   # the stop's signal
            signalled.set()
            release.wait()

        executor.submit_settlement(busy_callback)
        assert entered.wait(EXIT_THREAD_CHILD_WATCHDOG_S * runner_budget_scale)
        with executor._condition:
            callback_thread = next(iter(executor._callback_threads))
        assert_stop_joins_busy_thread(executor.stop_settlement_callbacks, callback_thread, signalled, release)
    finally:
        release.set()
        executor._stopping.set()
        with executor._condition:
            executor._condition.notify_all()
        for worker in executor._workers:
            worker.join(EXIT_THREAD_CHILD_WATCHDOG_S * runner_budget_scale)
        for thread in list(executor._callback_threads):
            thread.join(EXIT_THREAD_CHILD_WATCHDOG_S * runner_budget_scale)


def test_exit_stop_joins_busy_snapshot_verifier_waiter():
    from spendguard.platform import full_snapshot_retention
    saved = list(full_snapshot_retention._full_snapshot_waiters)
    signalled = threading.Event()
    release = threading.Event()

    class ExitFlagObservingVerifier:
        def poll(self):
            return None

        def wait(self):
            # The stop flips only a plain flag (no event), so the waiter notices it by
            # polling; the verdict never depends on when the poll fires.
            while not (full_snapshot_retention._full_snapshot_verifier_stopped or release.is_set()):
                release.wait(0.001)
            if full_snapshot_retention._full_snapshot_verifier_stopped:
                signalled.set()
                release.wait()
            return 0

    try:
        full_snapshot_retention._full_snapshot_verifier_stopped = False
        process = ExitFlagObservingVerifier()
        waiter = threading.Thread(target=process.wait, name="exit-join-probe-snapshot-waiter", daemon=True)
        waiter.start()
        full_snapshot_retention._full_snapshot_waiters[:] = [(waiter, process)]
        assert_stop_joins_busy_thread(full_snapshot_retention.stop_full_snapshot_verifier_waiters,
                                      waiter, signalled, release)
    finally:
        release.set()
        full_snapshot_retention._full_snapshot_waiters[:] = saved
        full_snapshot_retention._full_snapshot_verifier_stopped = False


def test_exit_stop_joins_busy_storm_planner():
    coalescer = make_exit_state_storm_coalescer()
    signalled = threading.Event()
    release = threading.Event()
    try:
        def busy_planner():
            with coalescer._cond:
                coalescer._cond.wait_for(lambda: coalescer._stop)
            signalled.set()
            release.wait()

        planner = threading.Thread(target=busy_planner, name="exit-join-probe-storm-planner", daemon=True)
        planner.start()
        coalescer._planner = planner
        assert_stop_joins_busy_thread(coalescer.stop_planner_at_exit, planner, signalled, release)
    finally:
        release.set()


def test_exit_stop_joins_busy_codex_pool_monitor():
    from types import SimpleNamespace
    from unittest.mock import Mock
    from spendguard.manage.token_operations import codex_daemon
    worker = SimpleNamespace(running=Mock(return_value=False), shutdown=Mock(),
                             ensure_running=Mock(return_value=None))
    pool = codex_daemon._CodexDaemonPool(lambda: worker, size=1)
    signalled = threading.Event()
    release = threading.Event()
    try:
        def busy_monitor():
            pool._pool_stopping.wait()
            signalled.set()
            release.wait()

        monitor = threading.Thread(target=busy_monitor, name="exit-join-probe-pool-monitor", daemon=True)
        monitor.start()
        pool._pool_monitor = monitor
        assert_stop_joins_busy_thread(pool.pool_shutdown, monitor, signalled, release)
    finally:
        release.set()


def test_exit_stop_joins_busy_managed_read_expiry_sweeper():
    from spendguard.store.spend_search import ledger_request_cursor
    saved_coordinator = ledger_request_cursor._DEFAULT_MANAGED_READ_EXPIRY_COORDINATOR
    coordinator = ledger_request_cursor.ManagedReadExpiryCoordinator()
    signalled = threading.Event()
    release = threading.Event()
    try:
        ledger_request_cursor._DEFAULT_MANAGED_READ_EXPIRY_COORDINATOR = coordinator

        def busy_sweeper():
            with coordinator.condition:
                coordinator.condition.wait_for(lambda: coordinator.stopping)
            signalled.set()
            release.wait()

        sweeper = threading.Thread(target=busy_sweeper, name="exit-join-probe-expiry", daemon=True)
        sweeper.start()
        coordinator.worker = sweeper
        assert_stop_joins_busy_thread(ledger_request_cursor.stop_managed_read_expiry_worker,
                                      sweeper, signalled, release)
    finally:
        release.set()
        ledger_request_cursor._DEFAULT_MANAGED_READ_EXPIRY_COORDINATOR = saved_coordinator


def test_exit_stop_joins_busy_codex_broker_serve_thread():
    from unittest.mock import Mock
    from spendguard.manage.token_operations import codex_daemon_broker
    broker = codex_daemon_broker._CodexDaemonBroker(Mock())
    broker._owner_pid = os.getpid()   # the owner branch is where the serve thread is joined
    signalled = threading.Event()
    release = threading.Event()
    try:
        def busy_serve():
            broker._stopping.wait()
            signalled.set()
            release.wait()

        serve = threading.Thread(target=busy_serve, name="exit-join-probe-broker-serve", daemon=True)
        serve.start()
        broker._serve_thread = serve
        assert_stop_joins_busy_thread(broker.broker_shutdown, serve, signalled, release)
    finally:
        release.set()


def test_two_blocked_workers_share_one_exit_deadline():
    """Two uncooperative workers cost ONE grace in total, not one grace each.

    Both stops receive the single deadline the coordinator computed; the first join
    consumes the whole grace, so the second join is offered exactly zero remaining
    time. A per-thread grace would hand the second join a fresh positive timeout and
    fail that assert — no wall-clock measurement is involved.
    """
    from spendguard.platform import package_process_lifecycle_hooks as coordinator
    grace_s = 0.2
    saved = (dict(coordinator._package_exit_stops), coordinator._package_exit_stopped,
             coordinator._package_exit_grace_reader, coordinator._package_exit_grace_default)
    never = threading.Event()
    join_timeouts = []
    deadlines = []
    workers = []
    try:
        for index in range(2):
            worker = threading.Thread(target=never.wait, name=f"exit-grace-probe-worker-{index}", daemon=True)
            worker.start()
            real_join = worker.join

            def recording_join(timeout=None, _real_join=real_join):
                join_timeouts.append(timeout)
                return _real_join(timeout=timeout)

            worker.join = recording_join
            workers.append(worker)

        def make_stop(index):
            def stop_uncooperative_worker(deadline):
                deadlines.append(deadline)
                coordinator.join_package_exit_thread(workers[index], deadline)
            return stop_uncooperative_worker

        coordinator._package_exit_stops = {
            "shared_grace_probe_first": (coordinator.EXIT_PHASE_PRODUCERS, make_stop(0), False),
            "shared_grace_probe_second": (coordinator.EXIT_PHASE_PRODUCERS, make_stop(1), False),
        }
        coordinator._package_exit_stopped = False
        coordinator.register_package_exit_grace_reader(lambda: grace_s, grace_s)
        coordinator.run_package_exit_stops()
        assert len(deadlines) == 2 and deadlines[0] == deadlines[1], deadlines
        assert all(worker.is_alive() for worker in workers)   # stops returned; workers never stopped
        assert join_timeouts[0] is not None and join_timeouts[0] > 0, join_timeouts
        assert join_timeouts[1] == 0.0, join_timeouts
    finally:
        coordinator._package_exit_stops = saved[0]
        coordinator._package_exit_stopped = saved[1]
        coordinator._package_exit_grace_reader = saved[2]
        coordinator._package_exit_grace_default = saved[3]
        never.set()
        for worker in workers:
            worker.join()


def test_fork_coordinator_latch_resets_in_child():
    run_exit_thread_probe("fork-coordinator-latch")


def test_fork_pool_reaper_restarts_in_child():
    run_exit_thread_probe("fork-pool-reaper")


def test_fork_managed_read_expiry_restarts_in_child():
    run_exit_thread_probe("fork-read-expiry")


def test_fork_codex_pool_reset_in_child():
    run_exit_thread_probe("fork-codex-pool")


def test_fork_grok_leader_pool_restarts_in_child():
    run_exit_thread_probe("fork-grok-leader-pool")


def test_fork_consumer_registration_restarts_in_child():
    run_exit_thread_probe("fork-consumer-registration")


def test_fork_settlement_executor_restarts_in_child():
    run_exit_thread_probe("fork-settlement")


def test_exit_grace_resolved_without_config_import():
    run_exit_thread_probe("grace-without-config-import")


def test_exit_cutoff_settlement_callback_recorded_abandoned():
    """A settlement callback still running at the exit grace is abandoned, never settled.

    Pre-fix the exit stop set the in-flight "finished" events without any abandoned
    record, so the cut-off callback was indistinguishable from a completed one in the
    executor's backlog accounting.
    """
    import time
    from spendguard.manage.routing import lane_balance
    executor = lane_balance._SettlementCallbackExecutor()
    release = threading.Event()
    entered = threading.Event()
    finished_early = threading.Event()
    try:
        executor.submit_settlement(finished_early.set)
        assert finished_early.wait(EXIT_THREAD_CHILD_WATCHDOG_S * runner_budget_scale)

        def cutoff_callback():
            entered.set()
            release.wait()

        executor.submit_settlement(cutoff_callback)
        assert entered.wait(EXIT_THREAD_CHILD_WATCHDOG_S * runner_budget_scale)
        assert executor.settlement_backlog()["abandoned"] == 0   # the finished callback stays finished
        with executor._condition:
            callback_thread = next(iter(executor._callback_threads))
        deadline = time.monotonic() + 0.05
        executor.stop_settlement_callbacks(deadline)
        assert callback_thread.is_alive()   # cut off at the grace: still running, never released
        backlog = executor.settlement_backlog()
        assert backlog["abandoned"] == 1, backlog
        assert backlog["callback_timeout_count"] == 1, backlog
    finally:
        release.set()
        executor._stopping.set()
        with executor._condition:
            executor._condition.notify_all()
        for worker in executor._workers:
            worker.join(EXIT_THREAD_CHILD_WATCHDOG_S * runner_budget_scale)
        for thread in list(executor._callback_threads):
            thread.join(EXIT_THREAD_CHILD_WATCHDOG_S * runner_budget_scale)


class FakeSnapshotVerifierProcess:
    """Verifier-child stand-in: poll/terminate/wait without spawning a process."""

    def __init__(self, running):
        self._exit_gate = threading.Event()
        if not running:
            self._exit_gate.set()
        self.terminated = False

    def poll(self):
        return 0 if self._exit_gate.is_set() else None

    def terminate(self):
        self.terminated = True
        self._exit_gate.set()

    def wait(self):
        self._exit_gate.wait()
        return 0


def test_exit_stop_emit_worker_handles_all_thread_states():
    from spendguard.egress import emit
    saved = (emit._worker, emit._q)
    if hasattr(emit, "_stopping"):
        emit._stopping = False   # the round-1 latch, present only before the fix
    try:
        emit._worker, emit._q = None, None          # never created
        emit.stop_emit_worker()
        import queue
        emit._worker, emit._q = threading.Thread(target=lambda: None), queue.Queue()   # never started
        emit.stop_emit_worker()
        emit._worker, emit._q = None, None          # running: the real worker, via the package start path
        emit._ensure_worker()
        worker = emit._worker
        emit.stop_emit_worker()
        assert worker is not None and not worker.is_alive()
        emit._worker, emit._q = finish_thread(lambda: None), queue.Queue()   # already finished
        emit.stop_emit_worker()
        emit.stop_emit_worker()                     # called twice
    finally:
        emit._worker, emit._q = saved


def test_kimi_exit_stop_registered_in_ledger_workers_phase():
    """The kimi daemon shutdown is a coordinator stop, not a private atexit hook."""
    from spendguard.manage.token_operations import kimi_daemon   # noqa: F401 — registration runs at import
    from spendguard.platform import package_process_lifecycle_hooks as coordinator
    registration = coordinator._package_exit_stops.get("kimi_daemon_shutdown")
    assert registration is not None, "kimi daemon shutdown is not registered with the package exit coordinator"
    assert registration[0] == coordinator.EXIT_PHASE_LEDGER_WORKERS, registration


def test_exit_stop_then_late_kimi_run_warm_refused():
    """A kimi prompt after the exit stop is refused with a recorded reason, never respawned."""
    from spendguard.manage.token_operations import kimi_daemon
    saved_stopped = getattr(kimi_daemon, "_kimi_exit_stopped", False)
    spawn_calls = []
    real_spawn = kimi_daemon._KimiAcpDaemon._spawn
    try:
        kimi_daemon._KimiAcpDaemon._spawn = lambda self: spawn_calls.append(self) or None
        exit_stop = getattr(kimi_daemon, "stop_kimi_daemon_at_exit", None)
        if exit_stop is None:
            kimi_daemon.shutdown()   # the pre-fix private-hook shape
        else:
            exit_stop()
        result = kimi_daemon.run_warm("exit-state-probe")
        assert result["error"] and "package exit" in result["error"], result
        assert not spawn_calls, "a late kimi submit spawned a server after the exit stop"
    finally:
        kimi_daemon._KimiAcpDaemon._spawn = real_spawn
        if hasattr(kimi_daemon, "_kimi_exit_stopped"):
            kimi_daemon._kimi_exit_stopped = saved_stopped


def test_exit_stop_then_late_grok_completion_refused():
    """A grok completion after the pool reap is refused, never run on an unreaped leader."""
    from spendguard.generate.execution import grok_exec
    from spendguard.platform import package_process_lifecycle_hooks as coordinator
    saved_pool = grok_exec._grok_leader_pool
    saved_stopped = getattr(grok_exec, "_grok_leader_pool_stopped", None)
    try:
        grok_exec._bin = lambda: None   # no CLI in this probe: the reap only removes the directory
        pool = grok_exec._warm_grok_leader_pool()
        assert pool is not None
        registration = coordinator._package_exit_stops.get("grok_leader_pool_reap")
        assert registration is not None and registration[0] == coordinator.EXIT_PHASE_LEDGER_WORKERS, \
            "grok leader pool reap is not registered with the package exit coordinator"
        exit_stop = getattr(grok_exec, "stop_grok_leader_pool_at_exit", None)
        if exit_stop is None:
            pool.reap()   # the pre-fix private-hook shape
        else:
            exit_stop()
        assert grok_exec._warm_grok_leader_pool() is None, \
            "a late grok submit still received a leader pool after the exit stop"
        result = grok_exec.run_prompt("exit-state-probe")
        assert result["error"] and "package exit" in result["error"], result
    finally:
        grok_exec._grok_leader_pool = saved_pool
        if saved_stopped is not None:
            grok_exec._grok_leader_pool_stopped = saved_stopped
        grok_exec._bin = lambda: None   # keep the CLI out of any reap still queued at process exit


def test_exit_stop_then_late_consumer_registration_refused():
    """A consumer registration after the exit wait is refused, never an unjoined worker."""
    from spendguard.generate.execution import adapters
    saved = (adapters._consumer_registration_started_pid, adapters._consumer_registration_workers,
             adapters._consumer_registration_exit_hook_registered,
             getattr(adapters, "_consumer_registration_exit_stopped", None))
    started_workers = []
    try:
        adapters._consumer_registration_started_pid = None
        adapters._consumer_registration_workers = []
        adapters._wait_for_consumer_registration_at_exit()   # the exit stop, both shapes
        adapters._start_consumer_registration()
        started_workers = list(adapters._consumer_registration_workers)
        for worker in started_workers:
            worker.join(EXIT_THREAD_CHILD_WATCHDOG_S * runner_budget_scale)
        assert not started_workers, "a late consumer registration started a worker after the exit stop"
        assert getattr(adapters, "_consumer_registration_exit_stopped", False) is True
    finally:
        adapters._consumer_registration_started_pid = saved[0]
        adapters._consumer_registration_workers = saved[1]
        adapters._consumer_registration_exit_hook_registered = saved[2]
        if saved[3] is not None:
            adapters._consumer_registration_exit_stopped = saved[3]


def test_exit_stop_then_late_emit_does_not_restart_worker():
    """The uniform start-after-stop rule: after the stop ran, the start path never
    starts the thread again and never raises into the caller's exit path."""
    from spendguard.egress import emit
    saved = (emit._worker, emit._q, emit._cfg_cache, emit._cfg_mtime)
    if hasattr(emit, "_stopping"):
        emit._stopping = False   # the round-1 latch, present only before the fix
    try:
        emit._worker, emit._q = None, None
        emit._ensure_worker()
        worker = emit._worker
        emit.stop_emit_worker()
        assert worker is not None and not worker.is_alive()
        os.environ["SPENDGUARD_WEBHOOK"] = "http://127.0.0.1:9/exit-state-probe"  # refused loopback; never leaves the host
        emit._cfg_cache = None   # force the env overlay to be re-read
        emit.emit({"kind": "realtime", "provider": "exit-state-probe", "model": "exit-state-probe", "cost": 0.0})
        assert not any(thread.name == "spendguard-emit" for thread in threading.enumerate())
    finally:
        os.environ.pop("SPENDGUARD_WEBHOOK", None)
        emit._worker, emit._q, emit._cfg_cache, emit._cfg_mtime = saved


def test_exit_stop_health_sweep_setup_worker_handles_all_thread_states():
    from spendguard.analyze.measurement import reliability
    saved = list(reliability._health_sweep_setup_threads)
    try:
        reliability._health_sweep_setup_threads.clear()   # never created
        reliability.stop_health_sweep_setup_worker()
        reliability._health_sweep_setup_threads.clear()
        reliability._health_sweep_setup_threads.append(threading.Thread(target=lambda: None))   # never started
        reliability.stop_health_sweep_setup_worker()
        reliability._health_sweep_setup_threads.clear()
        reliability._HEALTH_SWEEP_SETUP_STOP.clear()
        blocked = run_blocked_until(reliability._HEALTH_SWEEP_SETUP_STOP)   # running
        reliability._health_sweep_setup_threads.append(blocked)
        reliability.stop_health_sweep_setup_worker()
        assert not blocked.is_alive()
        reliability._health_sweep_setup_threads.clear()
        reliability._health_sweep_setup_threads.append(finish_thread(lambda: None))   # already finished
        reliability.stop_health_sweep_setup_worker()
        reliability.stop_health_sweep_setup_worker()   # called twice
    finally:
        reliability._health_sweep_setup_threads[:] = saved
        reliability._HEALTH_SWEEP_SETUP_STOP.clear()


def test_exit_stop_mcp_deadletter_worker_handles_all_thread_states():
    from spendguard.interface import mcp_fd_lifecycle
    saved = (mcp_fd_lifecycle._mcp_deadletter_worker, mcp_fd_lifecycle._mcp_next_deadletter_drain_at)
    try:
        mcp_fd_lifecycle._mcp_deadletter_worker = None   # never created
        mcp_fd_lifecycle.stop_mcp_deadletter_worker()
        mcp_fd_lifecycle._mcp_deadletter_worker = threading.Thread(target=lambda: None)   # never started
        mcp_fd_lifecycle.stop_mcp_deadletter_worker()
        mcp_fd_lifecycle._mcp_deadletter_stop.clear()
        blocked = run_blocked_until(mcp_fd_lifecycle._mcp_deadletter_stop)   # running
        mcp_fd_lifecycle._mcp_deadletter_worker = blocked
        mcp_fd_lifecycle.stop_mcp_deadletter_worker()
        assert not blocked.is_alive()
        mcp_fd_lifecycle._mcp_deadletter_worker = finish_thread(lambda: None)   # already finished
        mcp_fd_lifecycle.stop_mcp_deadletter_worker()
        mcp_fd_lifecycle.stop_mcp_deadletter_worker()   # called twice
    finally:
        mcp_fd_lifecycle._mcp_deadletter_worker, mcp_fd_lifecycle._mcp_next_deadletter_drain_at = saved
        mcp_fd_lifecycle._mcp_deadletter_stop.clear()


def test_exit_stop_mcp_health_operation_thread_handles_all_thread_states():
    from spendguard.interface import mcp_server
    saved = (mcp_server._mcp_health_operation_thread, mcp_server._mcp_health_operation_stop)
    try:
        mcp_server._mcp_health_operation_thread, mcp_server._mcp_health_operation_stop = None, None   # never created
        mcp_server.stop_mcp_health_operation_thread()
        mcp_server._mcp_health_operation_stop = threading.Event()
        mcp_server._mcp_health_operation_thread = threading.Thread(target=lambda: None)   # never started
        mcp_server.stop_mcp_health_operation_thread()
        gate = threading.Event()
        mcp_server._mcp_health_operation_stop = gate
        blocked = run_blocked_until(gate)   # running
        mcp_server._mcp_health_operation_thread = blocked
        mcp_server.stop_mcp_health_operation_thread()
        assert not blocked.is_alive()
        mcp_server._mcp_health_operation_thread = finish_thread(lambda: None)   # already finished
        mcp_server.stop_mcp_health_operation_thread()
        mcp_server.stop_mcp_health_operation_thread()   # called twice
    finally:
        mcp_server._mcp_health_operation_thread, mcp_server._mcp_health_operation_stop = saved


def test_exit_stop_codex_prewarm_thread_handles_all_thread_states():
    from spendguard.interface import mcp_server
    saved = (mcp_server._codex_prewarm_thread, mcp_server._codex_prewarm_stop)
    try:
        mcp_server._codex_prewarm_thread, mcp_server._codex_prewarm_stop = None, None   # never created
        mcp_server.stop_codex_prewarm_thread()
        mcp_server._codex_prewarm_stop = threading.Event()
        mcp_server._codex_prewarm_thread = threading.Thread(target=lambda: None)   # never started
        mcp_server.stop_codex_prewarm_thread()
        gate = threading.Event()
        mcp_server._codex_prewarm_stop = gate
        blocked = run_blocked_until(gate)   # running
        mcp_server._codex_prewarm_thread = blocked
        mcp_server.stop_codex_prewarm_thread()
        assert not blocked.is_alive()
        mcp_server._codex_prewarm_thread = finish_thread(lambda: None)   # already finished
        mcp_server.stop_codex_prewarm_thread()
        mcp_server.stop_codex_prewarm_thread()   # called twice
    finally:
        mcp_server._codex_prewarm_thread, mcp_server._codex_prewarm_stop = saved


def test_exit_stop_zero_billable_workers_handles_all_thread_states():
    from spendguard.manage.admission import escalation_ladder
    with escalation_ladder._zero_billable_workers_lock:
        saved = set(escalation_ladder._zero_billable_workers)
        escalation_ladder._zero_billable_workers.clear()   # never created
    try:
        escalation_ladder.stop_zero_billable_workers()
        unstarted = threading.Thread(target=lambda: None)
        with escalation_ladder._zero_billable_workers_lock:
            escalation_ladder._zero_billable_workers.add(unstarted)   # never started
        escalation_ladder.stop_zero_billable_workers()
        with escalation_ladder._zero_billable_workers_lock:
            escalation_ladder._zero_billable_workers.discard(unstarted)
        escalation_ladder._ZERO_BILLABLE_STOP.clear()
        blocked = run_blocked_until(escalation_ladder._ZERO_BILLABLE_STOP)   # running
        with escalation_ladder._zero_billable_workers_lock:
            escalation_ladder._zero_billable_workers.add(blocked)
        escalation_ladder.stop_zero_billable_workers()
        assert not blocked.is_alive()
        with escalation_ladder._zero_billable_workers_lock:
            escalation_ladder._zero_billable_workers.discard(blocked)
            escalation_ladder._zero_billable_workers.add(finish_thread(lambda: None))   # already finished
        escalation_ladder.stop_zero_billable_workers()
        escalation_ladder.stop_zero_billable_workers()   # called twice
    finally:
        with escalation_ladder._zero_billable_workers_lock:
            escalation_ladder._zero_billable_workers.clear()
            escalation_ladder._zero_billable_workers.update(saved)
        escalation_ladder._ZERO_BILLABLE_STOP.clear()


def test_exit_stop_settlement_callbacks_handles_all_thread_states():
    from spendguard.manage.routing import lane_balance
    executor = lane_balance._SettlementCallbackExecutor()
    try:
        assert all(worker.is_alive() for worker in executor._workers)
        executor.stop_settlement_callbacks()
        assert all(not worker.is_alive() for worker in executor._workers)
        executor.stop_settlement_callbacks()   # called twice
        executor._workers = [threading.Thread(target=lambda: None)]   # never started
        executor._callback_threads = {threading.Thread(target=lambda: None)}
        executor._stopping.clear()
        executor.stop_settlement_callbacks()
        executor._workers = [finish_thread(lambda: None)]   # already finished
        executor._callback_threads = {finish_thread(lambda: None)}
        executor._stopping.clear()
        executor.stop_settlement_callbacks()
        executor._workers = []   # never created
        executor._callback_threads = set()
        executor._stopping.clear()
        executor.stop_settlement_callbacks()
    finally:
        executor._stopping.set()
        with executor._condition:
            executor._condition.notify_all()


def test_exit_stop_snapshot_verifier_waiters_handles_all_thread_states():
    from spendguard.platform import full_snapshot_retention
    saved = list(full_snapshot_retention._full_snapshot_waiters)
    try:
        full_snapshot_retention._full_snapshot_waiters.clear()   # never created
        full_snapshot_retention.stop_full_snapshot_verifier_waiters()
        unstarted = threading.Thread(target=lambda: None)   # never started
        full_snapshot_retention._full_snapshot_waiters.append((unstarted, FakeSnapshotVerifierProcess(running=False)))
        full_snapshot_retention.stop_full_snapshot_verifier_waiters()
        full_snapshot_retention._full_snapshot_waiters.clear()
        process = FakeSnapshotVerifierProcess(running=True)   # running: the waiter blocks in process.wait
        waiter = threading.Thread(target=process.wait, daemon=True)
        waiter.start()
        full_snapshot_retention._full_snapshot_waiters.append((waiter, process))
        full_snapshot_retention.stop_full_snapshot_verifier_waiters()
        assert not process.terminated and waiter.is_alive()
        process.terminate()
        waiter.join()
        full_snapshot_retention._full_snapshot_waiters.clear()
        done_process = FakeSnapshotVerifierProcess(running=False)   # already finished
        full_snapshot_retention._full_snapshot_waiters.append((finish_thread(done_process.wait), done_process))
        full_snapshot_retention.stop_full_snapshot_verifier_waiters()
        full_snapshot_retention.stop_full_snapshot_verifier_waiters()   # called twice
    finally:
        full_snapshot_retention._full_snapshot_waiters[:] = saved
        full_snapshot_retention._full_snapshot_verifier_stopped = False   # fix-added flag; created here pre-fix


def test_exit_stop_ledger_pool_reaper_handles_all_thread_states():
    from spendguard.store.configuration.ledger_thread_pool_reaper import LedgerThreadPoolReaper
    reaper = LedgerThreadPoolReaper(threading.Condition())
    reaper.stop_ledger_thread_pool_reaper()   # never created
    reaper.stopping = False
    reaper.thread = threading.Thread(target=reaper.reap_ended_ledger_threads)   # never started
    reaper.stop_ledger_thread_pool_reaper()
    reaper.stopping = False
    owner_gate = threading.Event()
    owner = run_blocked_until(owner_gate, name="exit-state-probe-pool-owner")
    try:
        reaper.pools[owner] = {}   # running: a live owner keeps the reaper in its condition wait
        reaper.thread = threading.Thread(target=reaper.reap_ended_ledger_threads, daemon=True)
        reaper.thread.start()
        reaper_thread = reaper.thread
        reaper.stop_ledger_thread_pool_reaper()
        assert not reaper_thread.is_alive()
        reaper.thread = finish_thread(lambda: None)   # already finished
        reaper.stop_ledger_thread_pool_reaper()
        reaper.stop_ledger_thread_pool_reaper()   # called twice
    finally:
        reaper.stopping = True
        with reaper.condition:
            reaper.condition.notify_all()
        owner_gate.set()


def test_exit_stop_managed_read_expiry_worker_handles_all_thread_states():
    from spendguard.store.spend_search import ledger_request_cursor
    coordinator = ledger_request_cursor._DEFAULT_MANAGED_READ_EXPIRY_COORDINATOR
    saved_worker = coordinator.worker
    try:
        with coordinator.condition:
            coordinator.worker = None   # never created
        ledger_request_cursor.stop_managed_read_expiry_worker()
        with coordinator.condition:
            coordinator.stopping = False
            coordinator.worker = threading.Thread(target=lambda: None)   # never started
        ledger_request_cursor.stop_managed_read_expiry_worker()
        with coordinator.condition:
            coordinator.stopping = False
            coordinator.worker = threading.Thread(
                target=ledger_request_cursor._sweep_managed_read_deadlines, args=(coordinator,),
                name="exit-state-probe-expiry-sweep", daemon=True)
            coordinator.worker.start()   # running: the sweeper waits on the coordinator condition
        ledger_request_cursor.stop_managed_read_expiry_worker()
        assert coordinator.worker is None   # the sweeper cleared its own slot on the way out
        with coordinator.condition:
            coordinator.worker = finish_thread(lambda: None)   # already finished
        ledger_request_cursor.stop_managed_read_expiry_worker()
        ledger_request_cursor.stop_managed_read_expiry_worker()   # called twice
    finally:
        with coordinator.condition:
            coordinator.stopping = False
            coordinator.worker = saved_worker


def make_exit_state_storm_coalescer():
    from spendguard.manage.token_operations.storm_coalescer import StormCoalescer
    return StormCoalescer(
        execute_realtime=lambda request: {"text": "ok"},
        execute_batch=lambda items: {},
        batch_chunk_planner=lambda count, provider: {"chunks": [count]},
        sustainable_rate_per_s=1000.0, horizon_s=1.0)


def test_exit_stop_storm_planner_close_handles_all_thread_states():
    never_started = make_exit_state_storm_coalescer()   # never created
    never_started.close()
    never_started.close()   # called twice
    unstarted = make_exit_state_storm_coalescer()   # never started
    unstarted._planner = threading.Thread(target=lambda: None)
    unstarted._stop = False
    unstarted.close()
    running = make_exit_state_storm_coalescer()   # running: the planner via submit_request
    running.submit_request({"prompt": "exit-state-probe"}).result(timeout=60)
    running.close(wait=False)
    assert running._planner is not None and not running._planner.is_alive()
    running._stop = False
    running.close(wait=False)   # already finished
    stopped = make_exit_state_storm_coalescer()   # start-after-stop: a late submit resolves, never raises
    stopped.submit_request({"prompt": "exit-state-probe"}).result(timeout=60)
    exit_stop = getattr(stopped, "stop_planner_at_exit", None)
    if exit_stop is None:
        stopped.close(wait=False)   # the pre-fix exit-hook shape
    else:
        exit_stop()
    late = stopped.submit_request({"prompt": "exit-state-probe-late"})
    assert late.result(timeout=60)["error"]


def test_exit_stop_codex_pool_shutdown_handles_all_thread_states():
    from types import SimpleNamespace
    from unittest.mock import Mock
    from spendguard.manage.token_operations import codex_daemon

    def make_pool():
        worker = SimpleNamespace(running=Mock(return_value=False), shutdown=Mock(),
                                 ensure_running=Mock(return_value=None))
        return codex_daemon._CodexDaemonPool(lambda: worker, size=1)

    pool = make_pool()
    pool.pool_shutdown()   # never created (no monitor)
    pool = make_pool()
    pool._pool_monitor = threading.Thread(target=lambda: None)   # never started
    pool.pool_shutdown()
    pool = make_pool()
    monitor = run_blocked_until(pool._pool_stopping, name="exit-state-probe-pool-monitor")   # running
    pool._pool_monitor = monitor
    pool.pool_shutdown()
    assert not monitor.is_alive()
    pool = make_pool()
    finished = finish_thread(lambda: None)   # already finished
    pool._pool_monitor = finished
    pool.pool_shutdown()
    pool.pool_shutdown()   # called twice
    assert pool.pool_ensure_running() is None   # start-after-stop: nothing restarts
    assert pool._pool_monitor is finished


def test_exit_stop_codex_broker_shutdown_handles_all_thread_states():
    from unittest.mock import Mock
    from spendguard.manage.token_operations import codex_daemon_broker

    def make_broker():
        broker = codex_daemon_broker._CodexDaemonBroker(Mock())
        broker._owner_pid = os.getpid()   # the owner branch is where the serve thread is joined
        return broker

    broker = make_broker()
    broker.broker_shutdown()   # never created (no serve thread)
    broker = make_broker()
    broker._serve_thread = threading.Thread(target=lambda: None)   # never started
    broker.broker_shutdown()
    broker = make_broker()
    serve = run_blocked_until(broker._stopping, name="exit-state-probe-broker-serve")   # running
    broker._serve_thread = serve
    broker.broker_shutdown()
    assert not serve.is_alive()
    broker = make_broker()
    broker._serve_thread = finish_thread(lambda: None)   # already finished
    broker.broker_shutdown()
    broker.broker_shutdown()   # called twice (now the non-owner branch)
    assert broker.broker_ensure_running() is False   # start-after-stop: nothing restarts


if __name__ == "__main__":
    test_interpreter_exit_joins_package_threads()
    test_exit_joins_emit_worker()
    test_exit_joins_ledger_pool_reaper()
    test_exit_joins_mcp_deadletter_worker()
    test_exit_joins_storm_planner()
    test_exit_joins_settlement_callback_executor()
    test_exit_joins_health_sweep_setup_worker()
    test_exit_hook_clean_when_sweep_worker_never_started()
    test_blocked_worker_exit_hook_returns_within_shared_grace()
    test_deadletter_replay_precedes_ledger_close_registered_later()
    test_kimi_daemon_stops_before_late_ledger_close()
    test_grok_leader_pool_reaps_before_late_ledger_close()
    test_consumer_registration_wait_follows_ledger_close()
    test_kimi_exit_stop_registered_in_ledger_workers_phase()
    test_exit_stop_then_late_kimi_run_warm_refused()
    test_exit_stop_then_late_grok_completion_refused()
    test_exit_stop_then_late_consumer_registration_refused()
    test_fork_child_restarts_threads_with_parent_active()
    test_fork_child_restarts_threads_with_parent_stopped()
    test_reaper_join_removal_fails_exit_proof()
    test_exit_stop_joins_busy_emit_worker()
    test_exit_stop_joins_busy_mcp_deadletter_worker()
    test_exit_stop_joins_busy_zero_billable_worker()
    test_exit_stop_joins_busy_health_sweep_setup_worker()
    test_exit_stop_joins_busy_mcp_health_operation_thread()
    test_exit_stop_joins_busy_codex_prewarm_thread()
    test_exit_stop_joins_busy_settlement_callback()
    test_exit_stop_joins_busy_snapshot_verifier_waiter()
    test_exit_stop_joins_busy_storm_planner()
    test_exit_stop_joins_busy_codex_pool_monitor()
    test_exit_stop_joins_busy_managed_read_expiry_sweeper()
    test_exit_stop_joins_busy_codex_broker_serve_thread()
    test_two_blocked_workers_share_one_exit_deadline()
    test_fork_coordinator_latch_resets_in_child()
    test_fork_pool_reaper_restarts_in_child()
    test_fork_managed_read_expiry_restarts_in_child()
    test_fork_codex_pool_reset_in_child()
    test_fork_grok_leader_pool_restarts_in_child()
    test_fork_consumer_registration_restarts_in_child()
    test_fork_settlement_executor_restarts_in_child()
    test_exit_grace_resolved_without_config_import()
    test_exit_cutoff_settlement_callback_recorded_abandoned()
    test_exit_joins_zero_billable_worker()
    test_exit_joins_mcp_health_operation_thread()
    test_exit_joins_codex_prewarm_thread()
    test_exit_joins_snapshot_verifier_waiter()
    test_exit_joins_codex_broker_serve_waiter()
    test_exit_stop_emit_worker_handles_all_thread_states()
    test_exit_stop_then_late_emit_does_not_restart_worker()
    test_exit_stop_health_sweep_setup_worker_handles_all_thread_states()
    test_exit_stop_mcp_deadletter_worker_handles_all_thread_states()
    test_exit_stop_mcp_health_operation_thread_handles_all_thread_states()
    test_exit_stop_codex_prewarm_thread_handles_all_thread_states()
    test_exit_stop_zero_billable_workers_handles_all_thread_states()
    test_exit_stop_settlement_callbacks_handles_all_thread_states()
    test_exit_stop_snapshot_verifier_waiters_handles_all_thread_states()
    test_exit_stop_ledger_pool_reaper_handles_all_thread_states()
    test_exit_stop_managed_read_expiry_worker_handles_all_thread_states()
    test_exit_stop_storm_planner_close_handles_all_thread_states()
    test_exit_stop_codex_pool_shutdown_handles_all_thread_states()
    test_exit_stop_codex_broker_shutdown_handles_all_thread_states()
    print("[OK] interpreter exit joins package-started threads")
