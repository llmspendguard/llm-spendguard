"""Offline guards for exclusive warm Codex worker checkout and isolated recovery."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-codex-daemon-worker-pool-")
from _runner_budget_calibration import runner_budget_scale_from_environment_or_measurement
import concurrent.futures
import fcntl
import json
import os
import pathlib
import sys
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

os.environ.setdefault("SPENDGUARD_HOME", tempfile.mkdtemp(prefix="sg-codex-pool-"))
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from spendguard import codex_daemon
from spendguard import codex_exec, config
from spendguard import warm_stdio_daemon

POOL_GUARD_SIZE = 3
POOL_EVENT_TIMEOUT_S = 10
# A loaded CI runner can starve fake workers behind roughly twenty parallel shards.
# Keep thread-entry and rendezvous waits bounded, but allow a full scheduler minute.
POOL_THREAD_ENTRY_TIMEOUT_S = 60
# A future whose turn rendezvous waits up to the thread-entry bound must be awaited LONGER
# than that bound, or a starved thread entry fails the await while the rendezvous still allows it.
POOL_RENDEZVOUS_RESULT_TIMEOUT_S = POOL_THREAD_ENTRY_TIMEOUT_S + POOL_EVENT_TIMEOUT_S
POOL_QUEUE_TIMEOUT_S = 0.02
POOL_TRANSPORT_TIMEOUT_S = 0.5
POOL_TEST_PROMPT = "pool-guard"
POOL_SUCCESS_REPLY = {"text": "pool reply", "thread": "pool thread", "error": None}
POOL_AUTH_FIXTURE = b'{"auth_mode":"chatgpt","tokens":{}}'
POOL_CONFIG_FIXTURE = 'model = "fixture-model"\n[features]\nexample = false\n'
POOL_CHAOS_WRITE_BUDGET_S = 0.1
POOL_CHAOS_TURN_BUDGET_S = 0.8
POOL_CHAOS_RUNNER_SCALE = runner_budget_scale_from_environment_or_measurement()
# Fixed wall-clock window that simulates scheduler starvation for the negative assertion
# below (the wedged child must NOT be recycled while it reports progress); it scales with
# the machine so the health monitor sees the same number of ticks inside the window.
POOL_CHAOS_SCHEDULING_DELAY_S = POOL_CHAOS_TURN_BUDGET_S * 2 * POOL_CHAOS_RUNNER_SCALE
POOL_CHAOS_RETRY_BUDGET_S = 0.01
POOL_CHAOS_PIPE_BLOCK = b"x" * 65536
POOL_CHAOS_RECOVERY_PROMPT = "post-chaos"
POOL_CHAOS_TEMP_PREFIX = "sgc-"
POOL_CHAOS_SOCKET_FILENAME = "gate.sock"
# The broker can return the lease-deadline error before the pool's recovery thread has been
# registered (the serving thread's deadline return does not wait for the lease body), so the
# chaos wedge must await the wedged child's shutdown itself, not a snapshot of the recovery set.
POOL_CHAOS_SHUTDOWN_BUDGET_S = POOL_THREAD_ENTRY_TIMEOUT_S * POOL_CHAOS_RUNNER_SCALE
DEAD_OWNER_PID = 99999999
IMMEDIATE_STALE_AGE_S = 0.0
POOL_RESOURCE_BACKOFF_S = 0.001
POOL_RESOURCE_RESTART_THRESHOLD = 2
POOL_HANDSHAKE_SLOT_COUNT = 50
POOL_HANDSHAKE_ATTEMPTS_PER_SLOT = 3


def _pool_guard_fake_child(turn_handler=None):
    pool_guard_fake_activity_age_s = IMMEDIATE_STALE_AGE_S
    return SimpleNamespace(
        run_warm=Mock(side_effect=turn_handler, return_value=dict(POOL_SUCCESS_REPLY)),
        ensure_running=Mock(return_value=object()), running=Mock(return_value=True),
        seconds_since_last_activity=lambda: pool_guard_fake_activity_age_s,
        shutdown=Mock(), _cancel_idle_shutdown=Mock(), _schedule_idle_shutdown=Mock())


def _pool_guard_wait_recovery(pool):
    with pool._pool_lock:
        recoveries = list(pool._pool_recoveries)
    for recovery in recoveries:
        recovery.join(timeout=POOL_EVENT_TIMEOUT_S)
        assert not recovery.is_alive(), "worker recovery failed to return its lease"


def test_pool_recovery_snapshot_contains_only_started_threads():
    worker = _pool_guard_fake_child()
    pool = codex_daemon._CodexDaemonPool(lambda: worker, size=1)
    start_entered = threading.Event()
    snapshot_attempted = threading.Event()
    release_worker = threading.Event()
    snapshots = []
    worker.shutdown.side_effect = lambda: release_worker.wait(POOL_THREAD_ENTRY_TIMEOUT_S)

    def snapshot_during_start():
        assert start_entered.wait(POOL_THREAD_ENTRY_TIMEOUT_S)
        acquired = pool._pool_lock.acquire(blocking=False)
        if acquired:
            try:
                snapshots.extend(thread.ident for thread in pool._pool_recoveries)
            finally:
                pool._pool_lock.release()
            snapshot_attempted.set()
        else:
            snapshot_attempted.set()
            with pool._pool_lock:
                snapshots.extend(thread.ident for thread in pool._pool_recoveries)

    snapshot_thread = threading.Thread(target=snapshot_during_start)
    recovery = threading.Thread(target=pool._pool_recover_worker, args=(worker, False), daemon=True)
    original_start = recovery.start

    def start_after_snapshot_attempt():
        start_entered.set()
        assert snapshot_attempted.wait(POOL_THREAD_ENTRY_TIMEOUT_S)
        original_start()

    snapshot_thread.start()
    try:
        with patch.object(codex_daemon.threading, "Thread", return_value=recovery), \
                patch.object(recovery, "start", side_effect=start_after_snapshot_attempt):
            pool._pool_start_recovery(worker)
        snapshot_thread.join(POOL_THREAD_ENTRY_TIMEOUT_S)
        assert not snapshot_thread.is_alive()
        assert snapshots and all(ident is not None for ident in snapshots)
    finally:
        release_worker.set()
        snapshot_thread.join(POOL_THREAD_ENTRY_TIMEOUT_S)
        _pool_guard_wait_recovery(pool)


def test_pool_failed_spawns_back_off_without_restarting_owner():
    worker = _pool_guard_fake_child()
    worker.ensure_running.return_value = None
    settings = {**config.codex_daemon_pool_settings(),
                "respawn_backoff_s": POOL_RESOURCE_BACKOFF_S,
                "resource_exhaustion_backoff_s": POOL_RESOURCE_BACKOFF_S,
                "resource_exhaustion_restart_threshold": POOL_RESOURCE_RESTART_THRESHOLD,
                "health_interval_s": POOL_RESOURCE_BACKOFF_S * 4}
    with patch.object(config, "codex_daemon_pool_settings", return_value=settings):
        pool = codex_daemon._CodexDaemonPool(lambda: worker, size=1)
        delays, snapshots = [], []

        def advance_clock(delay):
            delays.append(delay)
            snapshots.append(pool.pool_lifecycle_status())
            return len(delays) == 3

        with patch.object(pool._pool_stopping, "wait", side_effect=advance_clock):
            pool._pool_recover_worker(worker)
    assert delays == [POOL_RESOURCE_BACKOFF_S, POOL_RESOURCE_BACKOFF_S * 2,
                      POOL_RESOURCE_BACKOFF_S * 4]
    assert not pool.pool_restart_requested()
    assert snapshots[0]["degraded_count"] == 1
    assert snapshots[0]["workers"][0]["state"] == "degraded"


def test_pool_handshake_timeouts_back_off_and_reach_lane_health():
    """Fifty silent initializers get at most three attempts each in the simulated retry window."""
    from spendguard import lanes
    from spendguard import dispatch
    from spendguard.dispatch import DispatchTimeout

    settings = {**config.codex_daemon_pool_settings(), "isolate_homes": False,
                "respawn_backoff_s": POOL_RESOURCE_BACKOFF_S,
                "resource_exhaustion_backoff_s": POOL_RESOURCE_BACKOFF_S,
                "health_interval_s": POOL_RESOURCE_BACKOFF_S * 4}
    sizing = {"effective_size": POOL_HANDSHAKE_SLOT_COUNT,
              "binding_limit": {"setting": "fixture", "value": POOL_HANDSHAKE_SLOT_COUNT}}
    with patch.object(config, "codex_daemon_pool_settings", return_value=settings), \
            patch.object(dispatch, "codex_pool_sizing_snapshot", return_value=sizing):
        pool = codex_daemon._CodexDaemonPool(codex_daemon._CodexDaemon, size=POOL_HANDSHAKE_SLOT_COUNT)
        assert pool._size == POOL_HANDSHAKE_SLOT_COUNT
        attempts = []
        for worker in pool._workers:
            delays = []

            def silent_initialize_spawn(worker=worker):
                attempts.append(1)
                assert not worker._handshake(object())
                return None

            def virtual_retry_wait(delay, delays=delays):
                delays.append(delay)
                return len(delays) == POOL_HANDSHAKE_ATTEMPTS_PER_SLOT

            with patch.object(worker, "_spawn", side_effect=silent_initialize_spawn), \
                    patch.object(worker, "_write_rpc") as initialize_write, \
                    patch.object(worker, "STARTUP_TIMEOUT_S", 0), \
                    patch.object(pool._pool_stopping, "wait", side_effect=virtual_retry_wait):
                pool._pool_recover_worker(worker)
            assert initialize_write.call_count == POOL_HANDSHAKE_ATTEMPTS_PER_SLOT
            assert all(call.args[1]["method"] == "initialize" for call in initialize_write.call_args_list)
            assert delays == [POOL_RESOURCE_BACKOFF_S, POOL_RESOURCE_BACKOFF_S * 2,
                              POOL_RESOURCE_BACKOFF_S * 4]
        assert len(attempts) == POOL_HANDSHAKE_SLOT_COUNT * POOL_HANDSHAKE_ATTEMPTS_PER_SLOT
        assert pool.pool_lifecycle_status()["degraded_count"] == POOL_HANDSHAKE_SLOT_COUNT
        with patch.object(pool._pool_stopping, "wait", side_effect=[False, True]), \
                patch.object(config, "save_state") as save, \
                patch.object(codex_daemon, "_reap_codex_orphans"), \
                patch.object(codex_daemon._execution_accessors, "resolve_reap_execution_codex_sessions",
                             return_value={"errors": []}), \
                patch.object(pool, "_slots", SimpleNamespace(acquire=Mock(side_effect=DispatchTimeout))):
            pool._pool_maintain_warmth()
        health = save.call_args.args[1]
        # The health consumer has a freshness deadline; own its clock so scheduler
        # delays cannot turn this propagation test into a stale-snapshot test.
        with patch.object(lanes.config, "load_state", return_value=health), \
                patch.object(lanes, "time", private_module_time(lanes, time=Mock(return_value=health["asof"]))):
            row = lanes._merge_codex_pool_health_snapshot([{"lane": "codex"}])[0]
        assert row["pool_degraded_count"] == POOL_HANDSHAKE_SLOT_COUNT
        assert row["pool_effective_size"] == POOL_HANDSHAKE_SLOT_COUNT


def test_pool_monitor_publishes_bounded_degraded_health():
    worker = _pool_guard_fake_child()
    settings = {**config.codex_daemon_pool_settings(), "health_interval_s": POOL_EVENT_TIMEOUT_S}
    with patch.object(config, "codex_daemon_pool_settings", return_value=settings):
        pool = codex_daemon._CodexDaemonPool(lambda: worker, size=1)
        pool._pool_degraded[0] = "fixture failure"
        with patch.object(pool._pool_stopping, "wait", side_effect=[False, True]), \
                patch.object(config, "save_state") as save, \
                patch.object(config, "CODEX_POOL_HEALTH_STATE_NAME", "pool-health-fixture", create=True), \
                patch.object(codex_daemon, "time", private_module_time(
                        codex_daemon, time=Mock(return_value=POOL_EVENT_TIMEOUT_S))), \
                patch.object(codex_daemon, "_reap_codex_orphans"), \
                patch.object(codex_daemon._execution_accessors, "resolve_reap_execution_codex_sessions",
                             return_value={"errors": []}):
            pool._pool_maintain_warmth()
        save.assert_called_once_with("pool-health-fixture", {
            "asof": POOL_EVENT_TIMEOUT_S, "degraded_count": 1, "effective_size": 1,
            "health_interval_s": POOL_EVENT_TIMEOUT_S}, loud=False)


def test_pool_shutdown_removes_isolated_worker_home():
    with tempfile.TemporaryDirectory(prefix=POOL_CHAOS_TEMP_PREFIX) as temp_root:
        created_homes = []

        def create_isolated_worker_home(index):
            worker_home = pathlib.Path(temp_root) / f"{codex_exec.CODEX_POOL_WORKER_PREFIX}{index}"
            worker_home.mkdir()
            created_homes.append(worker_home)
            return worker_home

        settings = {
            "size": 1, "isolate_homes": True, "health_interval_s": POOL_EVENT_TIMEOUT_S,
            "respawn_backoff_s": POOL_QUEUE_TIMEOUT_S,
        }
        with patch.object(codex_exec, "codex_daemon_worker_home", side_effect=create_isolated_worker_home), \
                patch.object(config, "codex_daemon_pool_settings", return_value=settings):
            pool = codex_daemon._CodexDaemonPool(_pool_guard_fake_child)
            assert created_homes[0].is_dir()
            pool.pool_shutdown()
            assert not created_homes[0].exists()


def test_worker_home_reaper_preserves_live_owner_and_removes_dead_owner():
    with tempfile.TemporaryDirectory(prefix=POOL_CHAOS_TEMP_PREFIX) as temp_root, patch.object(
            config, "codex_daemon_worker_home_stale_age_s", return_value=IMMEDIATE_STALE_AGE_S):
        live_home = pathlib.Path(temp_root) / f"{codex_exec.CODEX_POOL_WORKER_PREFIX}live"
        dead_home = pathlib.Path(temp_root) / f"{codex_exec.CODEX_POOL_WORKER_PREFIX}dead"
        live_home.mkdir()
        dead_home.mkdir()
        live_marker = {
            warm_stdio_daemon.WARM_OWNER_PID_ENV: str(os.getpid()),
            warm_stdio_daemon.WARM_OWNER_BOOT_ENV: str(warm_stdio_daemon.psutil.Process().create_time()),
        }
        dead_marker = {
            warm_stdio_daemon.WARM_OWNER_PID_ENV: str(DEAD_OWNER_PID),
            warm_stdio_daemon.WARM_OWNER_BOOT_ENV: live_marker[warm_stdio_daemon.WARM_OWNER_BOOT_ENV],
        }
        (live_home / config.CODEX_POOL_OWNER_MARKER_FILENAME).write_text(json.dumps(live_marker))
        (dead_home / config.CODEX_POOL_OWNER_MARKER_FILENAME).write_text(json.dumps(dead_marker))

        report = codex_daemon._reap_orphaned_codex_worker_homes(temp_root)

        assert live_home.is_dir()
        assert not dead_home.exists()
        assert str(dead_home) in report["reaped"]


def test_pool_parallel_turns_use_distinct_children_with_real_overlap():
    rendezvous = threading.Barrier(POOL_GUARD_SIZE)
    worker_identities = set()
    identities_lock = threading.Lock()
    workers = []

    def pool_parallel_factory():
        worker = _pool_guard_fake_child()

        def pool_parallel_turn(*args, **kwargs):
            with identities_lock:
                worker_identities.add(id(worker))
            rendezvous.wait(timeout=POOL_THREAD_ENTRY_TIMEOUT_S)
            return dict(POOL_SUCCESS_REPLY)

        worker.run_warm.side_effect = pool_parallel_turn
        workers.append(worker)
        return worker

    pool = codex_daemon._CodexDaemonPool(pool_parallel_factory, size=POOL_GUARD_SIZE)
    try:
        pool.ensure_running()
        assert len(workers) == POOL_GUARD_SIZE
        assert all(worker.ensure_running.called for worker in workers)
        with concurrent.futures.ThreadPoolExecutor(max_workers=POOL_GUARD_SIZE) as executor:
            futures = [executor.submit(pool.run_warm, prompt=POOL_TEST_PROMPT) for _ in range(POOL_GUARD_SIZE)]
            assert all(future.result(timeout=POOL_RENDEZVOUS_RESULT_TIMEOUT_S) == POOL_SUCCESS_REPLY
                       for future in futures)
        assert len(worker_identities) == POOL_GUARD_SIZE
    finally:
        pool.shutdown()


def test_pool_responsive_deadline_preserves_all_children():
    entered = threading.Event()
    release_timeout = threading.Event()
    workers = []

    def pool_wedge_turn(*args, **kwargs):
        entered.set()
        # Deadlock guard only: the reply is identical whether the test releases the wedge or
        # this bound lapses, and the outer wedged.result bound catches a genuinely stuck test.
        release_timeout.wait(POOL_RENDEZVOUS_RESULT_TIMEOUT_S)
        return {"text": None, "thread": None, "error": "deadline expired", "timed_out": True}

    def pool_wedge_factory():
        worker = _pool_guard_fake_child(pool_wedge_turn if not workers else None)
        workers.append(worker)
        return worker

    pool = codex_daemon._CodexDaemonPool(pool_wedge_factory, size=POOL_GUARD_SIZE)
    try:
        pool.ensure_running()
        with concurrent.futures.ThreadPoolExecutor(max_workers=POOL_GUARD_SIZE) as executor:
            wedged = executor.submit(pool.run_warm, prompt=POOL_TEST_PROMPT)
            assert entered.wait(POOL_THREAD_ENTRY_TIMEOUT_S)
            healthy = executor.submit(pool.run_warm, prompt=POOL_TEST_PROMPT)
            assert healthy.result(timeout=POOL_RENDEZVOUS_RESULT_TIMEOUT_S) == POOL_SUCCESS_REPLY
            assert not workers[0].shutdown.called
            release_timeout.set()
            wedged.result(timeout=POOL_EVENT_TIMEOUT_S)
        _pool_guard_wait_recovery(pool)
        assert not workers[0].shutdown.called
        assert all(not worker.shutdown.called for worker in workers[1:POOL_GUARD_SIZE])
        assert pool.run_warm(prompt=POOL_TEST_PROMPT) == POOL_SUCCESS_REPLY
    finally:
        release_timeout.set()
        pool.shutdown()


def test_pool_auth_error_recycles_child_and_fails_over_to_healthy_child():
    workers = []
    recovery_entered = threading.Event()
    recovery_release = threading.Event()

    def pool_auth_factory():
        worker = _pool_guard_fake_child()
        if not workers:
            worker.run_warm.return_value = {
                "text": None, "thread": None, "error": "credential rejected", "auth_error": True}
        workers.append(worker)
        return worker

    pool = codex_daemon._CodexDaemonPool(pool_auth_factory, size=POOL_GUARD_SIZE)
    try:
        pool.ensure_running()

        def pool_auth_stalled_restart():
            recovery_entered.set()
            assert recovery_release.wait(POOL_THREAD_ENTRY_TIMEOUT_S)
            return object()

        workers[0].ensure_running.side_effect = pool_auth_stalled_restart
        assert pool.run_warm(prompt=POOL_TEST_PROMPT) == POOL_SUCCESS_REPLY
        assert recovery_entered.wait(POOL_THREAD_ENTRY_TIMEOUT_S)
        assert not recovery_release.is_set()
        recovery_release.set()
        _pool_guard_wait_recovery(pool)
        assert workers[0].shutdown.called
        assert any(worker.run_warm.called for worker in workers[1:POOL_GUARD_SIZE])
        assert all(not worker.shutdown.called for worker in workers[1:POOL_GUARD_SIZE])
    finally:
        recovery_release.set()
        _pool_guard_wait_recovery(pool)
        pool.shutdown()


def test_pool_size_one_preserves_single_child_result_and_arguments_exactly():
    worker = _pool_guard_fake_child()
    options = {"model": "fixture-model", "thread": "fixture-thread", "reasoning": "low",
               "sandbox": "read-only", "timeout": POOL_EVENT_TIMEOUT_S, "recycle_on_timeout": False}
    with patch.dict(os.environ, {"SPENDGUARD_CODEX_DAEMON_POOL_SIZE": "1"}):
        pool = codex_daemon._CodexDaemonPool(lambda: worker)
        try:
            result = pool.run_warm(prompt=POOL_TEST_PROMPT, **options)
            assert result is worker.run_warm.return_value
            worker.run_warm.assert_called_once()
            child_options = worker.run_warm.call_args.kwargs
            assert {key: child_options[key] for key in options} == options
            assert child_options["prompt"] == POOL_TEST_PROMPT
            assert child_options["task_deadlines"].admission_deadline is not None
            assert callable(child_options["admission_callback"])
            assert len(pool._workers) == 1
        finally:
            pool.shutdown()


def test_pool_shared_and_isolated_homes_preserve_environment_and_private_copies():
    with tempfile.TemporaryDirectory(prefix="sg-pool-home-") as temporary:
        fixture_root = pathlib.Path(temporary)
        source_home = fixture_root / "source"
        source_home.mkdir()
        (source_home / codex_exec.CODEX_POOL_AUTH_FILENAME).write_bytes(POOL_AUTH_FIXTURE)
        (source_home / codex_exec.CODEX_POOL_CONFIG_FILENAME).write_text(POOL_CONFIG_FIXTURE)
        common_environment = {
            "SPENDGUARD_CODEX_DAEMON_POOL_HOME_ROOT": str(fixture_root / "workers"),
            "SPENDGUARD_CODEX_DAEMON_POOL_SIZE": str(POOL_GUARD_SIZE),
        }
        with patch.dict(os.environ, common_environment), patch.object(
                codex_exec, "_codex_home", return_value=str(source_home)):
            for isolated in (False, True):
                with patch.dict(os.environ, {
                        "SPENDGUARD_CODEX_DAEMON_POOL_ISOLATE_HOMES": str(isolated).lower()}):
                    pool = codex_daemon._CodexDaemonPool(codex_daemon._CodexDaemon)
                    try:
                        worker_homes = set()
                        for worker in pool._workers:
                            assert worker._keep_warm
                            with patch("spendguard.warm_stdio_daemon.threading.Timer") as idle_timer:
                                worker._schedule_idle_shutdown()
                                idle_timer.assert_not_called()
                            overrides = getattr(worker, "_environment_overrides", {})
                            launcher = str(pathlib.Path(sys.executable).resolve())
                            environment_without_codex_home = dict(os.environ)
                            environment_without_codex_home.pop("CODEX_HOME", None)
                            environment_without_codex_home.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
                            with patch.dict(os.environ, environment_without_codex_home, clear=True), patch.object(
                                    worker, "_spawn_cmd", return_value=[launcher]), patch(
                                    "spendguard.warm_stdio_daemon.subprocess.Popen", side_effect=OSError
                                    ) as spawn_attempt:
                                assert worker._spawn() is None
                            child_env = spawn_attempt.call_args.kwargs["env"]
                            assert child_env["HOME"] == os.environ["HOME"]
                            if not isolated:
                                assert "CODEX_HOME" not in overrides
                                assert "CODEX_HOME" not in child_env
                                continue
                            home = pathlib.Path(overrides["CODEX_HOME"])
                            assert child_env["CODEX_HOME"] == str(home)
                            assert home.is_absolute()
                            worker_homes.add(home)
                            assert "HOME" not in overrides
                            auth_path = home / codex_exec.CODEX_POOL_AUTH_FILENAME
                            config_path = home / codex_exec.CODEX_POOL_CONFIG_FILENAME
                            assert auth_path.read_bytes() == POOL_AUTH_FIXTURE
                            assert auth_path.stat().st_mode & 0o777 == codex_exec.CODEX_POOL_PRIVATE_FILE_MODE
                            assert config_path.stat().st_mode & 0o777 == codex_exec.CODEX_POOL_PRIVATE_FILE_MODE
                            import tomllib
                            copied_config = tomllib.loads(config_path.read_text())
                            source_config = tomllib.loads(POOL_CONFIG_FIXTURE)
                            assert copied_config.pop(codex_exec.CODEX_POOL_CREDENTIAL_STORE_KEY) == (
                                codex_exec.CODEX_POOL_CREDENTIAL_STORE_VALUE)
                            assert copied_config == source_config
                        assert len(worker_homes) == (POOL_GUARD_SIZE if isolated else 0)
                    finally:
                        pool.shutdown()


def test_pool_all_busy_wait_is_bounded_and_raised_worker_releases_slot():
    entered = threading.Barrier(POOL_GUARD_SIZE + 1)
    released = threading.Event()

    def pool_busy_turn(*args, **kwargs):
        entered.wait(timeout=POOL_THREAD_ENTRY_TIMEOUT_S)
        assert released.wait(POOL_THREAD_ENTRY_TIMEOUT_S)
        return dict(POOL_SUCCESS_REPLY)

    pool = codex_daemon._CodexDaemonPool(
        lambda: _pool_guard_fake_child(pool_busy_turn), size=POOL_GUARD_SIZE)
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=POOL_GUARD_SIZE) as executor:
            turns = [executor.submit(pool.run_warm, prompt=POOL_TEST_PROMPT)
                     for _ in range(POOL_GUARD_SIZE)]
            entered.wait(timeout=POOL_THREAD_ENTRY_TIMEOUT_S)
            blocked_result = pool.run_warm(prompt=POOL_TEST_PROMPT, timeout=POOL_QUEUE_TIMEOUT_S)
            assert blocked_result["error"]
            assert blocked_result["text"] is None
            released.set()
            assert all(turn.result(timeout=POOL_EVENT_TIMEOUT_S) == POOL_SUCCESS_REPLY for turn in turns)
        for worker in pool._workers:
            worker.run_warm.side_effect = RuntimeError("fixture worker failure")
        try:
            pool.run_warm(prompt=POOL_TEST_PROMPT)
        except RuntimeError:
            pass
        else:
            raise AssertionError("worker exception was swallowed")
        _pool_guard_wait_recovery(pool)
        for worker in pool._workers:
            worker.run_warm.side_effect = None
        assert pool.run_warm(prompt=POOL_TEST_PROMPT) == POOL_SUCCESS_REPLY
    finally:
        released.set()
        pool.shutdown()


def test_pool_auth_metadata_parses_protocol_and_actual_rpc_failure_paths():
    auth_error = {"message": "opaque protocol failure", "codexErrorInfo": {
        "httpConnectionFailed": {"httpStatusCode": codex_daemon._CODEX_AUTH_HTTP_STATUSES[0]}}}
    assert codex_daemon._codex_rpc_auth_failure(auth_error)
    assert not codex_daemon._codex_rpc_auth_failure({"message": "unauthorized authentication failed"})
    for failing_phase in ("thread/start", "turn/start", "turn/completed"):
        worker = codex_daemon._CodexDaemon()

        def pool_rpc_reply(process, message, worker=worker, failing_phase=failing_phase, **options):
            if options.get("admit_write"):
                options["admit_write"](lambda fd, payload: len(payload), None, b"fixture")
            waiter = worker._waiters[message["id"]]
            if message["method"] == failing_phase:
                response = {"id": message["id"], "error": auth_error}
            elif message["method"] == "thread/start":
                response = {"id": message["id"], "result": {"thread": {"id": "fixture-thread"},
                            "sandbox": {"type": "readOnly"}}}
            else:
                response = {"id": message["id"], "result": {"turn": {"id": "fixture-turn"}}}
                worker._on_response(waiter, response)
                worker._route_notification({"method": "turn/completed", "params": {
                    "threadId": "fixture-thread", "turn": {
                        "id": "fixture-turn", "status": "failed", "error": auth_error}}})
            waiter["msg"] = response
            waiter["event"].set()

        with patch.object(worker, "ensure_running", return_value=SimpleNamespace(pid=os.getpid())), patch(
                "spendguard.delegate_jobs.register_codex_session_lease"), patch(
                "spendguard.delegate_jobs.settle_codex_session_lease"), patch(
                "spendguard.delegate_jobs.record_delegate_codex_thread"), patch.object(
                worker, "_write_rpc", side_effect=pool_rpc_reply), patch.object(
                worker, "_schedule_idle_shutdown"):
            result = worker.run_warm(POOL_TEST_PROMPT, timeout=POOL_EVENT_TIMEOUT_S)
        assert result["auth_error"] is True, (failing_phase, result)
        assert result["text"] is None


def test_pool_transport_timeout_recycles_only_the_unresponsive_real_worker():
    entered = threading.Event()
    workers = []

    def pool_transport_never_reply(process, message, **options):
        entered.set()

    def pool_transport_factory():
        if workers:
            worker = _pool_guard_fake_child()
        else:
            worker = codex_daemon._CodexDaemon()
            worker.ensure_running = Mock(return_value=object())
            worker._write_rpc = Mock(side_effect=pool_transport_never_reply)
            worker.shutdown = Mock()
        workers.append(worker)
        return worker

    pool = codex_daemon._CodexDaemonPool(pool_transport_factory, size=POOL_GUARD_SIZE)
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=POOL_GUARD_SIZE) as executor:
            unresponsive = executor.submit(
                pool.run_warm, prompt=POOL_TEST_PROMPT, timeout=POOL_TRANSPORT_TIMEOUT_S)
            assert entered.wait(POOL_THREAD_ENTRY_TIMEOUT_S)
            healthy = executor.submit(pool.run_warm, prompt=POOL_TEST_PROMPT)
            assert healthy.result(timeout=POOL_RENDEZVOUS_RESULT_TIMEOUT_S) == POOL_SUCCESS_REPLY
            timeout_result = unresponsive.result(timeout=POOL_EVENT_TIMEOUT_S)
        assert timeout_result["error"]
        assert timeout_result["text"] is None
        _pool_guard_wait_recovery(pool)
        assert workers[0].shutdown.called
        assert all(not worker.shutdown.called for worker in workers[1:])
    finally:
        pool.shutdown()



def test_pool_retirement_prevents_late_retry_and_inflight_spawn_leaks():
    daemon = codex_daemon._CodexDaemon()
    entered_spawn = threading.Event()
    finish_spawn = threading.Event()
    fake_process = SimpleNamespace()

    def pool_retirement_delayed_spawn():
        entered_spawn.set()
        assert finish_spawn.wait(POOL_EVENT_TIMEOUT_S)
        return fake_process

    with patch.object(daemon, "_spawn", side_effect=pool_retirement_delayed_spawn) as spawn, patch.object(
            daemon, "_terminate") as terminate, concurrent.futures.ThreadPoolExecutor() as executor:
        pending_spawn = executor.submit(daemon.ensure_running)
        try:
            assert entered_spawn.wait(POOL_THREAD_ENTRY_TIMEOUT_S)
            daemon._retired_from_pool = True
            daemon.shutdown()
        finally:
            finish_spawn.set()
        assert pending_spawn.result(timeout=POOL_EVENT_TIMEOUT_S) is None
        terminate.assert_called_once_with(fake_process)
        assert daemon.ensure_running() is None
        assert spawn.call_count == 1
        assert daemon._proc is None


def test_pool_agentic_chaos_bounds_write_and_never_returning_turn_through_broker():
    """Mutation guard: removing either write deadline or leased-call watchdog MUST fail this test.

    The write case must return before the longer turn deadline, so the watchdog cannot mask a
    reverted write bound. The never-return case cannot be rescued by transport timeout handling.
    """
    for wedge_mode in ("stdin", "never-return"):
        _pool_chaos_exercise_wedge(wedge_mode)


def _pool_chaos_exercise_wedge(wedge_mode):
    from spendguard.codex_daemon_broker import _CodexDaemonBroker

    entered = threading.Event()
    release = threading.Event()
    allow_stall = threading.Event()
    write_finished = threading.Event()
    shutdown_observed = threading.Event()
    read_fd, write_fd = os.pipe()
    pipe = os.fdopen(write_fd, "wb", buffering=0)
    os.set_blocking(write_fd, False)
    try:
        while True:
            os.write(write_fd, POOL_CHAOS_PIPE_BLOCK)
    except BlockingIOError:
        pass
    os.set_blocking(write_fd, True)
    children = []
    transport = codex_daemon._CodexDaemon()
    process = SimpleNamespace(stdin=pipe)
    healthy_barrier = threading.Barrier(POOL_GUARD_SIZE - 1)

    def pool_chaos_healthy_turn(**kwargs):
        if kwargs["prompt"] == POOL_TEST_PROMPT:
            healthy_barrier.wait(timeout=POOL_THREAD_ENTRY_TIMEOUT_S)
        return dict(POOL_SUCCESS_REPLY)

    def pool_chaos_stuck_turn(**kwargs):
        entered.set()
        if wedge_mode == "stdin":
            try:
                transport._write_rpc(process, {"payload": POOL_TEST_PROMPT})
            except OSError:
                write_finished.set()
                release.wait()
        else:
            release.wait()
        return {"text": None, "thread": None, "error": "fixture wedge released"}

    def pool_chaos_child_factory():
        child = _pool_guard_fake_child(pool_chaos_stuck_turn if not children else pool_chaos_healthy_turn)
        if not children:
            child.seconds_since_last_activity = lambda: (
                POOL_CHAOS_TURN_BUDGET_S if allow_stall.is_set() else IMMEDIATE_STALE_AGE_S)
            child.shutdown.side_effect = shutdown_observed.set
        if len(children) >= POOL_GUARD_SIZE:
            child.ensure_running.side_effect = [None, object()]
        children.append(child)
        return child

    settings = config.codex_daemon_pool_settings()
    settings["health_interval_s"] = POOL_CHAOS_RETRY_BUDGET_S
    settings["respawn_backoff_s"] = POOL_CHAOS_RETRY_BUDGET_S
    admission = {**config.codex_daemon_admission_settings(), "lease_idle_s": POOL_CHAOS_WRITE_BUDGET_S}
    original_get = config._cfg_get

    def pool_chaos_config(section, key, default=None):
        overrides = {("advisor", "lane_write_timeout_s"): POOL_CHAOS_WRITE_BUDGET_S,
                     ("advisor", "codex_daemon_pool_health_interval_s"): POOL_CHAOS_RETRY_BUDGET_S}
        return overrides.get((section, key), original_get(section, key, default))

    with tempfile.TemporaryDirectory(prefix=POOL_CHAOS_TEMP_PREFIX, dir=tempfile.gettempdir()) as temporary, patch.object(
            config, "_cfg_get", side_effect=pool_chaos_config), patch.object(
            config, "codex_daemon_pool_settings", return_value=settings), patch.object(
            config, "codex_daemon_admission_settings", return_value=admission), patch(
            "spendguard.codex_daemon_broker._socket_path",
            return_value=pathlib.Path(temporary) / POOL_CHAOS_SOCKET_FILENAME):
        pool = codex_daemon._CodexDaemonPool(pool_chaos_child_factory, size=POOL_GUARD_SIZE)
        from spendguard.warm_stdio_daemon import _warm_owner_marker_env
        from spendguard.codex_daemon_broker import CODEX_BROKER_OWNER_LANE
        broker = _CodexDaemonBroker(pool, owner_marker=_warm_owner_marker_env(CODEX_BROKER_OWNER_LANE))
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=POOL_GUARD_SIZE + 1)
        try:
            assert broker._become_owner_if_available()
            listener = broker._listener
            wedged = executor.submit(broker._call_owner, {
                "prompt": "chaos-wedge", "timeout": POOL_THREAD_ENTRY_TIMEOUT_S,
                "recycle_on_timeout": True})
            assert entered.wait(POOL_THREAD_ENTRY_TIMEOUT_S)
            # Simulate scheduler starvation longer than the former caller deadline.
            release.wait(POOL_CHAOS_SCHEDULING_DELAY_S)
            # Force a failed first respawn; recovery must retry rather than silently return a dead slot.
            original_respawn_outcomes = iter((None, object()))

            def pool_chaos_respawn_original():
                outcome = next(original_respawn_outcomes)
                if outcome is not None:
                    # A successful respawn restores the stdin fixture's process health, too.
                    children[0].run_warm.side_effect = pool_chaos_healthy_turn
                return outcome

            children[0].ensure_running.side_effect = pool_chaos_respawn_original
            healthy = [executor.submit(broker._call_owner, {"prompt": POOL_TEST_PROMPT})
                       for _ in range(POOL_GUARD_SIZE - 1)]
            assert all(f.result(timeout=POOL_RENDEZVOUS_RESULT_TIMEOUT_S) == POOL_SUCCESS_REPLY
                       for f in healthy)
            assert not children[0].shutdown.called
            if wedge_mode == "stdin":
                assert write_finished.wait(POOL_EVENT_TIMEOUT_S), "blocked write did not hit its deadline"
            allow_stall.set()
            result = wedged.result(timeout=POOL_EVENT_TIMEOUT_S)
            assert result and result["error"]
            # The broker reply can arrive before the recovery thread is registered, so wait
            # for the wedged child's shutdown itself; registration precedes the shutdown call,
            # which makes the recovery snapshot below deterministic.
            assert shutdown_observed.wait(POOL_CHAOS_SHUTDOWN_BUDGET_S), (
                wedge_mode, "wedged child shutdown was not called within the scaled budget")
            assert children[0].shutdown.called
            _pool_guard_wait_recovery(pool)
            assert all(not child.shutdown.called for child in children[1:POOL_GUARD_SIZE])
            assert broker._listener is listener and broker.broker_running()
            # Check the recovered slot explicitly: monitor ordering must not hide a sick fixture.
            recovered_reply = pool._workers[0].run_warm(prompt=POOL_CHAOS_RECOVERY_PROMPT)
            assert recovered_reply == POOL_SUCCESS_REPLY, (wedge_mode, recovered_reply)
            broker_reply = broker._call_owner({"prompt": POOL_CHAOS_RECOVERY_PROMPT})
            assert broker_reply == POOL_SUCCESS_REPLY, (wedge_mode, broker_reply)
            with pool._pool_lock:
                assert len(pool._idle_workers) == POOL_GUARD_SIZE
            assert all(child.running() for child in pool._workers)
            # Full-strength proof: N distinct leases overlap after recovery.
            healthy_barrier = threading.Barrier(POOL_GUARD_SIZE)
            for child in pool._workers:
                child.run_warm.side_effect = pool_chaos_healthy_turn
            full = [executor.submit(broker._call_owner, {"prompt": POOL_TEST_PROMPT})
                    for _ in range(POOL_GUARD_SIZE)]
            assert all(f.result(timeout=POOL_RENDEZVOUS_RESULT_TIMEOUT_S) == POOL_SUCCESS_REPLY for f in full)
            assert fcntl.fcntl(write_fd, fcntl.F_GETFL) & os.O_NONBLOCK or wedge_mode == "never-return"
        finally:
            release.set()
            os.close(read_fd)
            executor.shutdown(wait=True)
            broker.broker_shutdown()
            pipe.close()


if __name__ == "__main__":
    for pool_guard_test in (
            test_pool_recovery_snapshot_contains_only_started_threads,
            test_pool_failed_spawns_back_off_without_restarting_owner,
            test_pool_handshake_timeouts_back_off_and_reach_lane_health,
            test_pool_monitor_publishes_bounded_degraded_health,
            test_pool_shutdown_removes_isolated_worker_home,
            test_worker_home_reaper_preserves_live_owner_and_removes_dead_owner,
            test_pool_parallel_turns_use_distinct_children_with_real_overlap,
            test_pool_responsive_deadline_preserves_all_children,
            test_pool_auth_error_recycles_child_and_fails_over_to_healthy_child,
            test_pool_size_one_preserves_single_child_result_and_arguments_exactly,
            test_pool_shared_and_isolated_homes_preserve_environment_and_private_copies,
            test_pool_all_busy_wait_is_bounded_and_raised_worker_releases_slot,
            test_pool_auth_metadata_parses_protocol_and_actual_rpc_failure_paths,
            test_pool_transport_timeout_recycles_only_the_unresponsive_real_worker,
            test_pool_retirement_prevents_late_retry_and_inflight_spawn_leaks,
            test_pool_agentic_chaos_bounds_write_and_never_returning_turn_through_broker):
        pool_guard_test()
        print("PASS", pool_guard_test.__name__)
