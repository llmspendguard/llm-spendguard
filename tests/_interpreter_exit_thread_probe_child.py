"""Child probe: start one package thread through the package's own code path, exit, report.

Scenario argv[1] selects which package thread to start; with no argument the probe
runs the doctor startup-gate flow (the original probe). The probe hook is registered
first, so it runs after every package hook: it drains any remaining exit hooks, runs
the scenario's extra exit checks, then reports every non-main thread with its FULL
stack so an unnamed package thread is visible through its package frames. Scenarios
that block a worker do so on the module's stop signal when the code has one
(getattr fallback: a never-set local event on code that predates the fix), so the
case is deterministic on both sides of the fix — never a timing race.
"""
import atexit
import os
import sys
import threading

DOCTOR_STARTUP_GATE_TEST = "tests/test_doctor_startup_gate_verdict.py"
EXIT_THREAD_PROBE_SENTINEL = "EXIT-THREAD-PROBE-COMPLETE"
PROBE_PACKAGE_EXIT_GRACE_S = 0.01
EXIT_GRACE_LAZY_RESOLVED_MARKER = "EXIT-GRACE-LAZY-RESOLVED"
EXIT_POOL_WORKER_BLOCKED_MARKER = "EXIT-POOL-WORKER-BLOCKED"
EXIT_POOL_CUTOFF_COUNTED_MARKER = "EXIT-POOL-CUTOFF-COUNTED"
PROBE_FIRST_OK_STRAGGLER_DEADLINE_S = 0.5

_exit_hooks_drained = False
_extra_exit_checks = []
_kept_pool_references = []


def report_threads_alive_after_exit_hooks():
    global _exit_hooks_drained
    if _exit_hooks_drained:
        return
    _exit_hooks_drained = True
    atexit._run_exitfuncs()
    for check in _extra_exit_checks:
        check()
    frames = sys._current_frames()
    for thread in threading.enumerate():
        if thread is threading.main_thread():
            continue
        locations = []
        frame = frames.get(thread.ident)
        while frame is not None:
            locations.append(f"{frame.f_code.co_filename}:{frame.f_lineno}")
            frame = frame.f_back
        print(f"ALIVE-THREAD name={thread.name!r} at={';'.join(locations) or 'no-frame'}",
              file=sys.stderr, flush=True)
    print(EXIT_THREAD_PROBE_SENTINEL, file=sys.stderr, flush=True)


atexit.register(report_threads_alive_after_exit_hooks)


def _scenario_emit_worker():
    """The webhook/OTel drain worker, started by the emit() fan-out."""
    import os
    os.environ["SPENDGUARD_WEBHOOK"] = "http://127.0.0.1:9/exit-probe"  # refused loopback; never leaves the host
    from spendguard.egress import emit
    emit.emit({"kind": "realtime", "provider": "exit-probe", "model": "exit-probe", "cost": 0.0})


def _scenario_ledger_pool_reaper():
    """The ledger thread-pool reaper, started by registering a pool from a worker thread."""
    from spendguard.store.configuration import ledger_connection
    registered = threading.Event()
    hold = threading.Event()

    def pool_owner():
        ledger_connection._LEDGER_THREAD_POOL_REAPER.register_ledger_thread_pool({})
        registered.set()
        hold.wait()   # stay alive so the reaper keeps sweeping this pool

    threading.Thread(target=pool_owner, name="exit-probe-pool-owner", daemon=True).start()
    registered.wait()


def _scenario_mcp_deadletter_worker():
    """The MCP deadletter drain worker, started by service_mcp_spend_deadletters."""
    import spendguard.store.money_ledger.ledger_deadletter as ledger_deadletter
    from spendguard.interface import mcp_fd_lifecycle
    from spendguard.manage.admission import admission_accessors

    spool = admission_accessors.resolve_spend_event_retry_paths()[0]
    spool.parent.mkdir(parents=True, exist_ok=True)
    spool.write_bytes(b'{"event": "exit-probe"}\n')

    def blocked_drain(*args, **kwargs):
        gate = getattr(mcp_fd_lifecycle, "_mcp_deadletter_stop", None)
        if gate is None:
            threading.Event().wait()   # pre-fix code has no stop signal: block forever
        else:
            gate.wait()
        return {"errors": [], "retained": [], "committed": []}

    ledger_deadletter.drain_spend_deadletter_events = blocked_drain
    mcp_fd_lifecycle.service_mcp_spend_deadletters()


def _scenario_storm_planner():
    """The storm coalescer planner, started by submit_request with injected fakes."""
    from spendguard.manage.token_operations.storm_coalescer import StormCoalescer
    coalescer = StormCoalescer(
        execute_realtime=lambda request: {"text": "ok"},
        execute_batch=lambda items: {},
        batch_chunk_planner=lambda count, provider: {"chunks": [count]},
        sustainable_rate_per_s=1000.0, horizon_s=1.0)
    # The fake resolves without any timing assumption; the planner then idles in its
    # condition wait, which is the state the exit hook must stop and join.
    coalescer.submit_request({"prompt": "exit-probe"}).result()


def _scenario_settlement_callback_executor():
    """The settlement workers and their per-task callback thread, started by the shared executor."""
    from spendguard.manage.routing import lane_balance
    executor = lane_balance._shared_settlement_callback_executor()

    def blocked_settlement():
        gate = getattr(executor, "_stopping", None)
        if gate is None:
            threading.Event().wait()   # pre-fix code has no stop signal: block forever
        else:
            gate.wait()

    executor.submit_settlement(blocked_settlement)


def _scenario_health_sweep_setup_worker():
    """The health sweep setup worker, started by sweep(run=True) and abandoned at the warmup deadline."""
    import time
    from spendguard.analyze.measurement import reliability
    real_plan = reliability.plan

    def blocked_plan():
        gate = getattr(reliability, "_HEALTH_SWEEP_SETUP_STOP", None)
        if gate is None:
            threading.Event().wait()   # pre-fix code has no stop signal: block forever
        else:
            gate.wait()
        return real_plan()

    reliability.plan = blocked_plan
    # The plan can never finish inside the deadline, so sweep returns through the
    # warmup-deadline branch while the setup worker is still blocked — on any machine.
    reliability.sweep(run=True, deadline=time.monotonic() + 0.2)


def _scenario_zero_billable_worker():
    """The zero-billable worker that outlives its call on the confirmed-cancel path."""
    from spendguard.manage.admission import escalation_ladder

    def blocked_run():
        gate = getattr(escalation_ladder, "_ZERO_BILLABLE_STOP", None)
        if gate is None:
            threading.Event().wait()   # pre-fix code has no stop signal: block forever
        else:
            gate.wait()

    outcome = escalation_ladder.cancel_on_zero_billable(
        blocked_run, 0.05, transport="subscription", cancel=lambda: True)
    assert outcome["stall_outcome"] == "stalled_zerobill_cancelled", outcome


def _scenario_mcp_health_operation_thread():
    """The MCP health operation thread, abandoned when the response deadline wins."""
    from spendguard.analyze.measurement import reliability
    from spendguard.interface import mcp_server

    def blocked_health_operation(args, deadline, progress, reasons):
        gate = getattr(mcp_server, "_mcp_health_operation_stop", None)
        if gate is None:
            threading.Event().wait()   # pre-fix code has no stop signal: block forever
        else:
            gate.wait()
        return {}

    mcp_server._health_operation_until_deadline = blocked_health_operation
    reliability.HEALTH_OVERALL_DEADLINE_S = 0.2
    mcp_server.capability_health_operation({})


def _scenario_codex_prewarm_thread():
    """The codex pre-warm thread, started by _prewarm_codex_daemon."""
    from spendguard.generate.execution import execution_accessors
    from spendguard.interface import mcp_server
    from spendguard.manage.token_operations import token_operations_accessors

    def blocked_resolve_ensure_running():
        gate = getattr(mcp_server, "_codex_prewarm_stop", None)
        if gate is None:
            threading.Event().wait()   # pre-fix code has no stop signal: block forever
        else:
            gate.wait()

    execution_accessors.resolve__daemon_enabled = lambda: True
    # The prewarm thread body calls resolve_ensure_running() itself, so the block
    # lives inside the resolver, not in the callable it returns.
    token_operations_accessors.resolve_ensure_running = blocked_resolve_ensure_running
    mcp_server._prewarm_codex_daemon()


def _scenario_codex_broker_serve_waiter():
    """Start the broker's accept waiter without starting provider workers."""
    from spendguard.manage.token_operations import codex_daemon
    from spendguard.manage.token_operations import codex_broker_owner

    broker = codex_daemon._DAEMON
    codex_broker_owner.launchd_codex_broker_owner_supported = lambda: False
    broker._local.ensure_running = lambda: None
    broker._local.pool_start_warming = lambda: None
    broker._local.shutdown = lambda deadline=None: None
    assert broker._become_owner_if_available()
    assert broker._serve_thread is not None and broker._serve_thread.is_alive()


def _scenario_snapshot_verifier_waiter():
    """The verifier waiter preserves accepted process work at package shutdown."""
    from unittest.mock import patch
    from spendguard.platform import full_snapshot_retention

    class WaitingVerifier:
        def __init__(self):
            self.done = threading.Event()
            self.terminated = False

        def poll(self):
            return 0 if self.done.is_set() else None

        def terminate(self):
            self.terminated = True
            self.done.set()

        def wait(self):
            self.done.wait()
            return 0

    process = WaitingVerifier()
    with patch("subprocess.Popen", return_value=process):
        full_snapshot_retention._start_full_snapshot_verifier("state", 0)

    def verifier_process_preserved_then_reaped():
        waiter, _ = full_snapshot_retention._full_snapshot_waiters[-1]
        assert not process.terminated, "exit stop cut off accepted verification"
        assert waiter.is_alive(), "waiter unexpectedly exited before verifier"
        process.terminate()  # test cleanup after checking the production exit policy
        waiter.join()

    _extra_exit_checks.append(verifier_process_preserved_then_reaped)


def _scenario_health_sweep_setup_never_started():
    """A setup worker whose start was suppressed must not trip the exit hook.

    Mirrors tests/test_reliability_unmeasured_health.py's warmup test, which
    patches threading.Thread.start: the worker object is registered but never
    started, and a stop hook that joins it raises RuntimeError at interpreter
    exit (exit code stays 0, so only the stderr text exposes it).
    """
    import queue
    from unittest.mock import patch
    from spendguard.analyze.measurement import reliability
    with patch("threading.Thread.start"), patch("queue.Queue.get", side_effect=queue.Empty):
        reliability.sweep(run=True)


def _scenario_blocked_worker_respects_shared_grace():
    """The exit hook returns while an uncooperative setup worker is still blocked."""
    import json
    import time
    from spendguard.store.configuration import config
    from spendguard.analyze.measurement import reliability

    config.CONFIG_JSON.parent.mkdir(parents=True, exist_ok=True)
    config.CONFIG_JSON.write_text(json.dumps({
        config.PACKAGE_EXIT_GRACE_CONFIG_SECTION: {
            config.PACKAGE_EXIT_GRACE_CONFIG_KEY: PROBE_PACKAGE_EXIT_GRACE_S,
        },
    }))
    entered = threading.Event()
    release = threading.Event()

    def blocked_plan():
        entered.set()
        release.wait()
        return None

    reliability.plan = blocked_plan
    reliability.sweep(run=True, deadline=time.monotonic() + reliability.HEALTH_WARMUP_DEADLINE_S)
    entered.wait()

    def check_grace_returned():
        assert any(worker.is_alive() for worker in reliability._health_sweep_setup_threads)
        print("BLOCKED-WORKER-EXIT-HOOK-RETURNED", file=sys.stderr, flush=True)
        release.set()
        for worker in reliability._health_sweep_setup_threads:
            worker.join()

    _extra_exit_checks.append(check_grace_returned)


def _scenario_deadletter_precedes_late_ledger_close():
    """Replay finishes before ledger close even when that phase registers last."""
    import spendguard.store.money_ledger.ledger_deadletter as ledger_deadletter
    from spendguard.interface import mcp_fd_lifecycle
    from spendguard.manage.admission import admission_accessors

    observed = []
    entered = threading.Event()
    spool = admission_accessors.resolve_spend_event_retry_paths()[0]
    spool.parent.mkdir(parents=True, exist_ok=True)
    spool.write_bytes(b'{}\n')

    def replay(*args, **kwargs):
        entered.set()
        mcp_fd_lifecycle._mcp_deadletter_stop.wait()
        observed.append("replay")
        return {"errors": [], "retained": [], "committed": []}

    ledger_deadletter.drain_spend_deadletter_events = replay
    mcp_fd_lifecycle.service_mcp_spend_deadletters()
    entered.wait()
    from spendguard.store.money_ledger import ledger_writer
    from spendguard.platform.package_process_lifecycle_hooks import (
        EXIT_PHASE_LEDGER_CLOSE, register_package_exit_stop,
    )
    ledger_writer.close_ledger_writers = lambda: observed.append("close")
    register_package_exit_stop("ledger_writer_close", EXIT_PHASE_LEDGER_CLOSE,
                               lambda _deadline: ledger_writer.close_ledger_writers(), persistent=True)
    _extra_exit_checks.append(lambda: observed == ["replay", "close"] or
                              (_ for _ in ()).throw(AssertionError(observed)))


def _scenario_fork_can_start_after_parent_stop(stop_parent):
    """Fork child gets fresh owner and coordinator state in either parent state."""
    import os
    from spendguard.egress import emit
    from spendguard.platform.package_process_lifecycle_hooks import run_package_exit_stops

    emit._ensure_worker()
    if stop_parent:
        run_package_exit_stops()
    child_pid = os.fork()
    if child_pid == 0:
        emit._ensure_worker()
        worker = emit._worker
        assert worker is not False and worker.is_alive()
        run_package_exit_stops()
        assert not worker.is_alive()
        return
    _, status = os.waitpid(child_pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status


def _scenario_reaper_join_mutation_guard():
    """The reaper's join must run; removing only it fails this probe."""
    from spendguard.store.configuration.ledger_thread_pool_reaper import LedgerThreadPoolReaper

    reaper = LedgerThreadPoolReaper(threading.Condition())
    registered = threading.Event()
    release = threading.Event()

    def register_from_owner():
        reaper.register_ledger_thread_pool({})
        registered.set()
        release.wait()

    owner = threading.Thread(target=register_from_owner, daemon=True)
    owner.start()
    registered.wait()
    worker = reaper.thread
    original_join = worker.join
    joined = threading.Event()

    def observed_join(*args, **kwargs):
        joined.set()
        return original_join(*args, **kwargs)

    worker.join = observed_join
    def assert_join_and_release_owner():
        assert joined.is_set(), "reaper join was removed"
        release.set()
        owner.join()

    _extra_exit_checks.append(assert_join_and_release_owner)


def _scenario_fork_coordinator_latch_resets_in_child():
    """A parent-stopped coordinator must run fresh stops in the forked child."""
    import os
    from spendguard.platform.package_process_lifecycle_hooks import (
        EXIT_PHASE_PRODUCERS, register_package_exit_stop, run_package_exit_stops,
    )
    parent_ran = []
    register_package_exit_stop("fork_latch_parent_probe", EXIT_PHASE_PRODUCERS,
                               lambda _deadline: parent_ran.append("parent"))
    run_package_exit_stops()
    assert parent_ran == ["parent"]
    child_pid = os.fork()
    if child_pid == 0:
        child_ran = []
        register_package_exit_stop("fork_latch_child_probe", EXIT_PHASE_PRODUCERS,
                                   lambda _deadline: child_ran.append("child"))
        run_package_exit_stops()
        assert child_ran == ["child"], "child stop never ran: the one-way latch survived the fork"
        assert parent_ran == ["parent"], "the parent's non-persistent stop re-ran in the child"
        return
    _, status = os.waitpid(child_pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status


def _scenario_fork_pool_reaper_restarts_in_child():
    """The forked child's fresh reaper starts for the child's own pool registration."""
    import os
    from spendguard.store.configuration import ledger_connection
    from spendguard.platform.package_process_lifecycle_hooks import run_package_exit_stops

    registered = threading.Event()
    hold = threading.Event()

    def pool_owner():
        ledger_connection._LEDGER_THREAD_POOL_REAPER.register_ledger_thread_pool({})
        registered.set()
        hold.wait()   # stay alive so the reaper keeps sweeping this pool

    threading.Thread(target=pool_owner, name="exit-probe-pool-owner", daemon=True).start()
    registered.wait()
    assert ledger_connection._LEDGER_THREAD_POOL_REAPER.thread is not None
    child_pid = os.fork()
    if child_pid == 0:
        child_reaper = ledger_connection._LEDGER_THREAD_POOL_REAPER
        assert child_reaper.thread is None, "child inherited the parent's reaper thread"
        child_registered = threading.Event()
        child_hold = threading.Event()

        def child_pool_owner():
            child_reaper.register_ledger_thread_pool({})
            child_registered.set()
            child_hold.wait()

        child_owner = threading.Thread(target=child_pool_owner,
                                       name="exit-probe-child-pool-owner", daemon=True)
        child_owner.start()
        child_registered.wait()
        reaper_thread = child_reaper.thread
        assert reaper_thread is not None and reaper_thread.is_alive(), \
            "the child's own registration never started a fresh reaper"
        run_package_exit_stops()
        assert not reaper_thread.is_alive()
        child_hold.set()
        child_owner.join()
        return
    _, status = os.waitpid(child_pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status


def _scenario_fork_managed_read_expiry_restarts_in_child():
    """The forked child's fresh expiry coordinator starts its own sweeper."""
    import os
    from spendguard.store.spend_search import ledger_request_cursor
    from spendguard.platform.package_process_lifecycle_hooks import run_package_exit_stops

    class IdleExpiryState:
        scope = None   # never deadline-expired: the sweeper just idles on its condition

    ledger_request_cursor._register_managed_read_expiry(
        IdleExpiryState(), ledger_request_cursor._DEFAULT_MANAGED_READ_EXPIRY_COORDINATOR)
    assert ledger_request_cursor._DEFAULT_MANAGED_READ_EXPIRY_COORDINATOR.worker is not None
    child_pid = os.fork()
    if child_pid == 0:
        coordinator = ledger_request_cursor._DEFAULT_MANAGED_READ_EXPIRY_COORDINATOR
        assert coordinator.worker is None, "child inherited the parent's expiry sweeper"
        ledger_request_cursor._register_managed_read_expiry(IdleExpiryState(), coordinator)
        assert coordinator.worker is not None and coordinator.worker.is_alive(), \
            "the child's own registration never started a fresh sweeper"
        run_package_exit_stops()
        assert coordinator.worker is None, "expiry sweeper survived the child's exit stop"
        return
    _, status = os.waitpid(child_pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status


def _scenario_fork_codex_pool_reset_in_child():
    """The codex pool discards its inherited monitor; the child's exit stop completes."""
    import os
    from spendguard.manage.token_operations import codex_daemon
    from spendguard.platform.package_process_lifecycle_hooks import run_package_exit_stops

    pool = codex_daemon._LOCAL_DAEMON
    assert pool._pool_monitor is None

    def hold_monitor():
        pool._pool_stopping.wait()

    monitor = threading.Thread(target=hold_monitor, name="exit-probe-pool-monitor", daemon=True)
    monitor.start()
    pool._pool_monitor = monitor
    child_pid = os.fork()
    if child_pid == 0:
        assert pool._pool_monitor is None, "child inherited the parent's pool monitor"
        assert pool._workers == [] and not pool._pool_recoveries, \
            "child inherited pool workers or recovery threads"
        run_package_exit_stops()
        return
    _, status = os.waitpid(child_pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status


def _scenario_fork_grok_leader_pool_restarts_in_child():
    """The forked child builds, uses, and reaps its OWN grok leader pool."""
    import os
    from spendguard.generate.execution import grok_exec
    from spendguard.platform.package_process_lifecycle_hooks import run_package_exit_stops

    grok_exec._bin = lambda: None   # no CLI here: a reap only removes the pool directory
    parent_pool = grok_exec._warm_grok_leader_pool()
    assert parent_pool is not None
    child_pid = os.fork()
    if child_pid == 0:
        assert grok_exec._grok_leader_pool is None, "child inherited the parent's leader pool"
        child_pool = grok_exec._warm_grok_leader_pool()
        assert child_pool is not None and child_pool is not parent_pool, \
            "the child's own warm never built a fresh leader pool"
        socket_path = child_pool.acquire_grok_leader_socket()
        child_pool.release_grok_leader_socket(socket_path)   # the child's pool is usable
        child_pool_directory = child_pool._directory
        run_package_exit_stops()
        assert not child_pool_directory.exists(), "the child's exit stop never reaped the child's pool"
        assert parent_pool._directory.exists(), "the child's exit stop reaped the PARENT's pool"
        return
    _, status = os.waitpid(child_pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status


def _scenario_fork_consumer_registration_restarts_in_child():
    """The forked child registers its OWN consumer-registration wait with the coordinator."""
    import os
    from spendguard.generate.execution import adapters
    from spendguard.platform.package_process_lifecycle_hooks import run_package_exit_stops

    adapters._start_consumer_registration()
    for worker in list(adapters._consumer_registration_workers):
        worker.join()   # real fleet registration against the scenario's fresh home; bounded local work
    child_pid = os.fork()
    if child_pid == 0:
        assert adapters._consumer_registration_started_pid is None, \
            "child inherited the parent's consumer-registration start"
        observed = []
        real_wait = adapters._wait_for_consumer_registration_at_exit

        def recording_wait(*args, **kwargs):
            observed.append("wait")
            return real_wait(*args, **kwargs)

        adapters._wait_for_consumer_registration_at_exit = recording_wait
        adapters._start_consumer_registration()
        child_workers = list(adapters._consumer_registration_workers)
        assert len(child_workers) == 1, "the child's own start never started a fresh registration worker"
        for worker in child_workers:
            worker.join()   # real fleet registration in the child; bounded local work, never a wait on timing
        run_package_exit_stops()
        assert observed == ["wait"], "the child's exit run never ran the child's registration wait"
        return
    _, status = os.waitpid(child_pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status


def _scenario_fork_settlement_executor_restarts_in_child():
    """The forked child builds a fresh settlement executor and stops it cleanly."""
    import os
    from spendguard.manage.routing import lane_balance
    from spendguard.platform.package_process_lifecycle_hooks import run_package_exit_stops

    executor = lane_balance._shared_settlement_callback_executor()
    assert all(worker.is_alive() for worker in executor._workers)
    child_pid = os.fork()
    if child_pid == 0:
        child_executor = lane_balance._shared_settlement_callback_executor()
        assert child_executor is not executor, "child inherited the parent's settlement executor"
        assert not child_executor._tasks, "child inherited queued settlement work"
        assert all(worker.is_alive() for worker in child_executor._workers), \
            "the child's fresh executor never started its workers"
        run_package_exit_stops()
        assert all(not worker.is_alive() for worker in child_executor._workers)
        return
    _, status = os.waitpid(child_pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status


def _scenario_exit_grace_resolved_without_config_import():
    """A worker started with configuration never imported still gets the DECLARED grace.

    `import spendguard.__main__` is the CLI-launch path: the package root skips its
    eager domain load, so nothing imports configuration before the worker starts. The
    coordinator is a leaf and never imports configuration, so the declared grace
    reaches it only because stop registration resolves THROUGH the configuration
    surface (register_configured_package_exit_stop), whose platform-side seam
    installs the grace reader; registering straight with the coordinator would
    grant zero. The probe parent runs this scenario with GATE_DISABLE=1 so the
    venv's own gate hook does not pre-import the package.
    """
    import time
    import spendguard.__main__   # noqa: F401 — CLI-launch import: lazy package root
    from spendguard.platform.package_process_lifecycle_hooks import (
        EXIT_PHASE_PRODUCERS, join_package_exit_thread,
    )
    assert "spendguard.store.configuration.config" not in sys.modules, \
        "configuration was imported before the worker started"
    stop_entered = threading.Event()
    recorded = {}

    def grace_worker():
        stop_entered.wait()

    worker = threading.Thread(target=grace_worker, name="exit-probe-grace-worker", daemon=True)
    worker.start()

    def record_exit_deadline(deadline):
        recorded["deadline"] = deadline
        recorded["entered_at"] = time.monotonic()
        stop_entered.set()
        join_package_exit_thread(worker, deadline)

    from spendguard.store.configuration import register_configured_package_exit_stop
    register_configured_package_exit_stop("exit_grace_lazy_probe", EXIT_PHASE_PRODUCERS,
                                          record_exit_deadline)

    def check_declared_grace_reached_the_stop():
        from spendguard.store.configuration import config
        declared = float(config._cfg_get(config.PACKAGE_EXIT_GRACE_CONFIG_SECTION,
                                         config.PACKAGE_EXIT_GRACE_CONFIG_KEY,
                                         config.PACKAGE_EXIT_GRACE_DEFAULT_S))
        granted = recorded["deadline"] - recorded["entered_at"]
        assert granted > declared / 2, \
            f"worker was granted {granted}s of the declared {declared}s grace"
        print(EXIT_GRACE_LAZY_RESOLVED_MARKER, file=sys.stderr, flush=True)
        worker.join()

    _extra_exit_checks.append(check_declared_grace_reached_the_stop)


def _scenario_kimi_daemon_before_late_ledger_close():
    """The warm kimi server stops in the ledger-workers phase, before a ledger close registered later.

    The coordinator is run DIRECTLY, so the verdict never depends on atexit ordering: on pre-fix
    code the daemon shutdown is a private atexit hook the coordinator does not know, the close
    observes a live server, and the assert below fires; post-fix the shutdown runs in its phase
    first. The server is the repo's fake ACP server, started through the real run_warm path.
    """
    import os
    from pathlib import Path
    from spendguard.manage.token_operations import kimi_daemon
    from spendguard.platform.package_process_lifecycle_hooks import (
        EXIT_PHASE_LEDGER_CLOSE, run_package_exit_stops,
    )
    from spendguard.store.configuration import register_configured_package_exit_stop
    from spendguard.store.configuration.lane_subprocess_env import CLI_TEST_OFFLINE_ENVIRONMENT_KEY

    fake_server = Path(__file__).with_name("fake_kimi_acp_server.py").resolve()
    # The gate runs every child with the CLI-offline signal set; the fake ACP server is the
    # repo's lane fixture (the same one tests/test_kimi_daemon_acp_server.py drives), never a
    # real subscription CLI, so the spawn lifts the signal for this call only, as those tests do.
    cli_offline = os.environ.pop(CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    try:
        reply = kimi_daemon.run_warm("exit-probe", kimi_cli_path=str(fake_server))
    finally:
        if cli_offline is not None:
            os.environ[CLI_TEST_OFFLINE_ENVIRONMENT_KEY] = cli_offline
    assert reply["error"] is None, reply
    server = kimi_daemon._DAEMON._proc
    assert server is not None and server.poll() is None
    observed = {}

    def record_ledger_close(_deadline):
        observed["server_dead_at_ledger_close"] = server.poll() is not None

    register_configured_package_exit_stop(
        "exit_probe_kimi_late_ledger_close", EXIT_PHASE_LEDGER_CLOSE, record_ledger_close)
    run_package_exit_stops()
    assert observed.get("server_dead_at_ledger_close") is True, observed
    assert server.poll() is not None


def _scenario_grok_leader_pool_before_late_ledger_close():
    """The grok leader pool is reaped in the ledger-workers phase, before a ledger close registered later.

    Same direct-coordinator shape as the kimi scenario: pre-fix the reap is a private atexit hook
    the coordinator does not run, so the close still sees the pool directory.
    """
    from spendguard.generate.execution import grok_exec
    from spendguard.platform.package_process_lifecycle_hooks import (
        EXIT_PHASE_LEDGER_CLOSE, run_package_exit_stops,
    )
    from spendguard.store.configuration import register_configured_package_exit_stop

    grok_exec._bin = lambda: None   # no CLI here: the reap only removes the pool directory
    pool = grok_exec._warm_grok_leader_pool()
    observed = {}

    def record_ledger_close(_deadline):
        observed["pool_directory_gone_at_ledger_close"] = not pool._directory.exists()

    register_configured_package_exit_stop(
        "exit_probe_grok_late_ledger_close", EXIT_PHASE_LEDGER_CLOSE, record_ledger_close)
    run_package_exit_stops()
    assert observed.get("pool_directory_gone_at_ledger_close") is True, observed
    assert not pool._directory.exists()


def _scenario_consumer_registration_after_ledger_close():
    """The consumer-registration wait runs in the waiters phase, AFTER the ledger close.

    Pre-fix the wait is a private atexit hook, so the direct coordinator run records only the
    close and the assert fires; post-fix the wait is a coordinator stop in the later phase.
    """
    from spendguard.generate.execution import adapters
    from spendguard.platform.package_process_lifecycle_hooks import (
        EXIT_PHASE_LEDGER_CLOSE, run_package_exit_stops,
    )
    from spendguard.store.configuration import register_configured_package_exit_stop

    observed = []
    real_wait = adapters._wait_for_consumer_registration_at_exit

    def recording_wait(*args, **kwargs):
        observed.append("wait")
        return real_wait(*args, **kwargs)

    adapters._wait_for_consumer_registration_at_exit = recording_wait
    adapters._start_consumer_registration()
    for worker in list(adapters._consumer_registration_workers):
        worker.join()   # real fleet registration against the scenario's fresh home; bounded local work
    register_configured_package_exit_stop(
        "exit_probe_registration_early_ledger_close", EXIT_PHASE_LEDGER_CLOSE,
        lambda _deadline: observed.append("close"))
    run_package_exit_stops()
    assert observed == ["close", "wait"], observed


def _write_probe_exit_grace_config():
    """Declare the tiny probe grace so a cut-off pool is bounded on any machine."""
    import json
    from spendguard.store.configuration import config
    config.CONFIG_JSON.parent.mkdir(parents=True, exist_ok=True)
    config.CONFIG_JSON.write_text(json.dumps({
        config.PACKAGE_EXIT_GRACE_CONFIG_SECTION: {
            config.PACKAGE_EXIT_GRACE_CONFIG_KEY: PROBE_PACKAGE_EXIT_GRACE_S,
        },
    }))


def _probe_pool_factory():
    """The post-fix pool factory, or None on pre-fix source (the defect shape)."""
    try:
        from spendguard.store.configuration import new_package_exit_bounded_executor
    except ImportError:
        return None
    return new_package_exit_bounded_executor


def _expect_pool_cutoff_recorded(factory):
    """Exit check (post-fix only): the cut-off pool and its still-running call were counted."""
    if factory is None:
        return   # pre-fix source has no factory and no record; the exit-bound wait carries the proof
    from spendguard.store.configuration import package_exit_pool_health
    health = package_exit_pool_health()
    assert health["pools_cut_off"] >= 1 and health["calls_abandoned"] >= 1, health
    print(EXIT_POOL_CUTOFF_COUNTED_MARKER, file=sys.stderr, flush=True)


def _scenario_exit_pool_straggler_first_ok():
    """A first_ok straggler (shutdown(wait=False) site) blocked at exit must not hold the process."""
    _write_probe_exit_grace_config()
    from spendguard.generate.execution import vendor_call
    factory = _probe_pool_factory()
    blocked_entered = threading.Event()

    def blocked_call(vendor, model, prompt, **kwargs):
        blocked_entered.set()
        print(EXIT_POOL_WORKER_BLOCKED_MARKER, flush=True)
        os.read(0, 1)   # the parent releases the worker (byte or EOF) if the process cannot exit
        return vendor_call.Result(vendor_call.TRANSPORT_ERROR, vendor, model,
                                  error="exit-probe-released", purpose="exit-probe")

    vendor_call.call = blocked_call
    vendor_call.first_ok([("exit-probe-vendor", "exit-probe-model")], "exit-probe",
                         deadline_s=PROBE_FIRST_OK_STRAGGLER_DEADLINE_S)
    blocked_entered.wait()   # the straggler worker is blocked before the main thread returns
    _extra_exit_checks.append(lambda: _expect_pool_cutoff_recorded(factory))


def _scenario_exit_pool_with_drain_conv():
    """A with-block (full-drain) site whose caller is a daemon thread: the pool is still
    draining a blocked classify worker when the main thread returns."""
    _write_probe_exit_grace_config()
    from spendguard.analyze.learning import conv
    factory = _probe_pool_factory()
    blocked_entered = threading.Event()

    def blocked_classify(model, body, **kwargs):
        blocked_entered.set()
        print(EXIT_POOL_WORKER_BLOCKED_MARKER, flush=True)
        os.read(0, 1)
        return {"text": "", "error": "exit-probe-released"}

    conv._execution_accessors.resolve_call = blocked_classify
    chunks = [{"id": "exit-probe-1", "text": "openai api call spent $0.42 on 1000 tokens"}]
    caller = threading.Thread(target=lambda: conv.classify_evidence(chunks, run=True),
                              name="exit-probe-conv-caller", daemon=True)
    caller.start()
    blocked_entered.wait()
    _extra_exit_checks.append(lambda: _expect_pool_cutoff_recorded(factory))


def _scenario_exit_pool_owned_storm():
    """The storm coalescer's long-lived pools: a blocked realtime worker must not hold exit."""
    _write_probe_exit_grace_config()
    from spendguard.manage.token_operations.storm_coalescer import StormCoalescer
    factory = _probe_pool_factory()
    blocked_entered = threading.Event()

    def blocked_realtime(request):
        blocked_entered.set()
        print(EXIT_POOL_WORKER_BLOCKED_MARKER, flush=True)
        os.read(0, 1)
        return {"text": "exit-probe-released"}

    coalescer = StormCoalescer(
        execute_realtime=blocked_realtime,
        execute_batch=lambda items: {},
        batch_chunk_planner=lambda count, provider: {"chunks": [count]},
        sustainable_rate_per_s=1000.0, horizon_s=1.0)
    _kept_pool_references.append(coalescer)
    coalescer.submit_request({"prompt": "exit-probe"})
    blocked_entered.wait()
    _extra_exit_checks.append(lambda: _expect_pool_cutoff_recorded(factory))


def _scenario_exit_pool_queued_cancelled():
    """Queued work that never started is cancelled at the exit stop; the running one is abandoned."""
    _write_probe_exit_grace_config()
    import concurrent.futures
    factory = _probe_pool_factory() or concurrent.futures.ThreadPoolExecutor   # pre-fix: the defect shape
    prefixed = factory is not concurrent.futures.ThreadPoolExecutor
    pool = factory(max_workers=1, thread_name_prefix="exit-probe")
    blocked_entered = threading.Event()

    def blocked_call():
        blocked_entered.set()
        print(EXIT_POOL_WORKER_BLOCKED_MARKER, flush=True)
        os.read(0, 1)
        return "finished-after-release"

    running = pool.submit(blocked_call)
    queued = pool.submit(lambda: "queued-ran")
    blocked_entered.wait()
    _kept_pool_references.append(pool)

    def check_queued_cancelled_and_cutoff_counted():
        if not prefixed:
            return   # pre-fix source: no factory, no record; the exit-bound wait carries the proof
        assert queued.cancelled(), "queued work that never started was not cancelled at the exit stop"
        try:
            queued.result()
        except concurrent.futures.CancelledError:
            pass
        else:
            raise AssertionError("a cancelled queued call must surface CancelledError to its waiter")
        assert not running.done(), "the cut-off running call was recorded as finished"
        _expect_pool_cutoff_recorded(factory)

    _extra_exit_checks.append(check_queued_cancelled_and_cutoff_counted)


def _scenario_exit_pool_fork_child_use():
    """A forked child creates and uses its own factory pool after the parent used one."""
    from spendguard.store.configuration import new_package_exit_bounded_executor   # new capability: no fallback
    from spendguard.platform.package_process_lifecycle_hooks import run_package_exit_stops
    parent_pool = new_package_exit_bounded_executor(max_workers=1, thread_name_prefix="exit-probe-parent")
    _kept_pool_references.append(parent_pool)
    assert parent_pool.submit(lambda: 21).result() * 2 == 42
    child_pid = os.fork()
    if child_pid == 0:
        child_pool = new_package_exit_bounded_executor(max_workers=2, thread_name_prefix="exit-probe-child")
        _kept_pool_references.append(child_pool)
        assert child_pool.submit(lambda value: value + 1, 41).result() == 42, \
            "the forked child could not run work on its own pool"
        run_package_exit_stops()
        refused = child_pool.submit(lambda: "never")
        assert refused.cancelled(), "a submit after the child's exit stop was not refused"
        child_pool.shutdown(wait=True)
        return
    _, status = os.waitpid(child_pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status


def _scenario_exit_pool_fork_inherited_refused():
    """A pool inherited across fork refuses the child's submit with the defined outcome:
    an already-cancelled Future, never a strand on the parent's dead work queue."""
    from spendguard.store.configuration import new_package_exit_bounded_executor   # new capability: no fallback
    parent_pool = new_package_exit_bounded_executor(max_workers=1, thread_name_prefix="exit-probe-parent")
    _kept_pool_references.append(parent_pool)
    assert parent_pool.submit(lambda: 21).result() * 2 == 42   # the parent pool works and has a worker
    child_pid = os.fork()
    if child_pid == 0:
        refused = parent_pool.submit(lambda: "stranded")
        assert refused.cancelled(), "an inherited pool accepted the forked child's submit"
        return
    _, status = os.waitpid(child_pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status


_SCENARIO_DISPATCH = {
    "emit-worker": _scenario_emit_worker,
    "ledger-pool-reaper": _scenario_ledger_pool_reaper,
    "mcp-deadletter-worker": _scenario_mcp_deadletter_worker,
    "storm-planner": _scenario_storm_planner,
    "settlement-callback-executor": _scenario_settlement_callback_executor,
    "health-sweep-setup-worker": _scenario_health_sweep_setup_worker,
    "health-sweep-setup-never-started": _scenario_health_sweep_setup_never_started,
    "zero-billable-worker": _scenario_zero_billable_worker,
    "mcp-health-operation-thread": _scenario_mcp_health_operation_thread,
    "codex-prewarm-thread": _scenario_codex_prewarm_thread,
    "codex-broker-serve-waiter": _scenario_codex_broker_serve_waiter,
    "snapshot-verifier-waiter": _scenario_snapshot_verifier_waiter,
    "blocked-worker-shared-grace": _scenario_blocked_worker_respects_shared_grace,
    "deadletter-before-late-ledger-close": _scenario_deadletter_precedes_late_ledger_close,
    "kimi-daemon-before-late-ledger-close": _scenario_kimi_daemon_before_late_ledger_close,
    "grok-leader-pool-before-late-ledger-close": _scenario_grok_leader_pool_before_late_ledger_close,
    "consumer-registration-after-ledger-close": _scenario_consumer_registration_after_ledger_close,
    "fork-parent-active": lambda: _scenario_fork_can_start_after_parent_stop(False),
    "fork-parent-stopped": lambda: _scenario_fork_can_start_after_parent_stop(True),
    "reaper-join-mutation-guard": _scenario_reaper_join_mutation_guard,
    "fork-coordinator-latch": _scenario_fork_coordinator_latch_resets_in_child,
    "fork-pool-reaper": _scenario_fork_pool_reaper_restarts_in_child,
    "fork-read-expiry": _scenario_fork_managed_read_expiry_restarts_in_child,
    "fork-codex-pool": _scenario_fork_codex_pool_reset_in_child,
    "fork-grok-leader-pool": _scenario_fork_grok_leader_pool_restarts_in_child,
    "fork-consumer-registration": _scenario_fork_consumer_registration_restarts_in_child,
    "fork-settlement": _scenario_fork_settlement_executor_restarts_in_child,
    "grace-without-config-import": _scenario_exit_grace_resolved_without_config_import,
    "exit-pool-straggler-first-ok": _scenario_exit_pool_straggler_first_ok,
    "exit-pool-with-drain-conv": _scenario_exit_pool_with_drain_conv,
    "exit-pool-owned-storm": _scenario_exit_pool_owned_storm,
    "exit-pool-queued-cancelled": _scenario_exit_pool_queued_cancelled,
    "exit-pool-fork-child-use": _scenario_exit_pool_fork_child_use,
    "exit-pool-fork-inherited-refused": _scenario_exit_pool_fork_inherited_refused,
}


_scenario = sys.argv[1] if len(sys.argv) > 1 else None
if _scenario is None:
    with open(DOCTOR_STARTUP_GATE_TEST) as doctor_test_source:
        exec(compile(doctor_test_source.read(), DOCTOR_STARTUP_GATE_TEST, "exec"),
             {"__name__": "__main__", "__file__": DOCTOR_STARTUP_GATE_TEST})
else:
    _SCENARIO_DISPATCH[_scenario]()
