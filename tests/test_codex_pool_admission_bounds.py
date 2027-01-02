"""Offline phase-one cap, bounded FIFO, frame deadline and watchdog regression guards."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-codex-pool-admission-bounds-")
import contextlib
import math
import os
from concurrent.futures import ThreadPoolExecutor
import socket
import subprocess
import threading
import tempfile
from pathlib import Path
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from _private_module_time import private_module_time


from spendguard import codex_daemon, codex_daemon_broker, config
from spendguard.manage.token_operations import dispatch, warm_stdio_daemon
from spendguard.store.configuration import config_store  # _cfg moved here; admission settings read it bare
from spendguard.dispatch import DispatchTimeout, _Bucket

ADMISSION_TEST_WAIT_S = 5.0
ADMISSION_TEST_READ_S = 0.05
ADMISSION_TEST_TURN_S = 0.05
ADMISSION_TEST_IDLE_S = ADMISSION_TEST_TURN_S / 2
ADMISSION_TEST_WAITER_COUNT = 2
ADMISSION_TEST_POOL_SIZE = 1
ADMISSION_TEST_QUEUE_KEY = "offline-codex-admission"
ADMISSION_TEST_PROMPT = "offline admission fixture"
ADMISSION_TEST_BROKER_ATTEMPT_CAP = 4
ADMISSION_TEST_BROKER_DEADLINE_S = 0.3
ADMISSION_TEST_BROKER_TIMING_ALLOWANCE_S = 0.15
ADMISSION_TEST_REAL_TIME_BUDGET_RATIO = 20
ADMISSION_TEST_RECOVERY_POOL_SIZE = 2
ADMISSION_TEST_REPLY = {"text": "admitted", "error": None}
ADMISSION_PIPE_FILL_BLOCK = b"x" * 4096


class CodexAdmissionBoundsGuards(unittest.TestCase):
    def test_pool_refused_commit_releases_slot_without_provider_call(self):
        def refuse_worker_turn(**kwargs):
            if kwargs.get("admission_callback") and not kwargs["admission_callback"]():
                return {"reason": "dispatch_saturated", "error": "codex admission refused"}
            return dict(ADMISSION_TEST_REPLY)

        worker = SimpleNamespace(run_warm=Mock(side_effect=refuse_worker_turn),
                                 ensure_running=Mock(return_value=object()), shutdown=Mock(),
                                 running=Mock(return_value=True))
        pool = codex_daemon._CodexDaemonPool(lambda: worker, size=ADMISSION_TEST_POOL_SIZE)
        try:
            result = pool.run_warm(ADMISSION_TEST_PROMPT, admission_timeout=ADMISSION_TEST_WAIT_S,
                                   admission_callback=lambda: False, recycle_on_timeout=False)
            self.assertEqual(result.get("reason"), "dispatch_saturated")
            worker.run_warm.assert_called_once()
            self.assertEqual(pool.run_warm(ADMISSION_TEST_PROMPT, recycle_on_timeout=False), ADMISSION_TEST_REPLY)
        finally:
            pool.shutdown()

    def test_admission_config_defaults_overrides_and_validation(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(config_store, "_cfg", return_value={}):
            settings = config.codex_daemon_admission_settings()
            self.assertEqual(settings["max_waiters"], config.CODEX_DAEMON_MAX_WAITERS_DEFAULT)
            self.assertEqual(settings["request_read_timeout_s"], config.CODEX_DAEMON_REQUEST_READ_TIMEOUT_DEFAULT_S)
            self.assertIs(settings["recycle_on_timeout"], True)
            with patch.object(config_store, "_cfg", return_value={"advisor": {
                    "codex_daemon_max_waiters": ADMISSION_TEST_WAITER_COUNT,
                    "codex_daemon_request_read_timeout_s": ADMISSION_TEST_READ_S,
                    "codex_daemon_recycle_on_timeout": False}}):
                settings = config.codex_daemon_admission_settings()
                self.assertEqual(settings["max_waiters"], ADMISSION_TEST_WAITER_COUNT)
                self.assertEqual(settings["request_read_timeout_s"], ADMISSION_TEST_READ_S)
                self.assertIs(settings["recycle_on_timeout"], False)
                with patch.dict(os.environ, {"SPENDGUARD_CODEX_DAEMON_MAX_WAITERS": "0",
                                            "SPENDGUARD_CODEX_DAEMON_RECYCLE_ON_TIMEOUT": "true"}):
                    self.assertEqual(config.codex_daemon_admission_settings()["max_waiters"], 0)
                    self.assertIs(config.codex_daemon_admission_settings()["recycle_on_timeout"], True)
            for invalid in ("0", "-1", "inf", "nan"):
                with patch.dict(os.environ, {"SPENDGUARD_CODEX_DAEMON_REQUEST_READ_TIMEOUT_S": invalid}):
                    with self.assertRaises(ValueError):
                        config.codex_daemon_admission_settings()
            with patch.dict(os.environ, {"SPENDGUARD_CODEX_DAEMON_MAX_WAITERS": "-1"}):
                with self.assertRaises(ValueError):
                    config.codex_daemon_admission_settings()
            with patch.dict(os.environ, {"SPENDGUARD_CODEX_DAEMON_RECYCLE_ON_TIMEOUT": "false"}):
                self.assertIs(config.codex_daemon_admission_settings()["recycle_on_timeout"], False)

    def test_broker_unreachable_never_invokes_local_start_or_turn(self):
        local = Mock()
        broker = codex_daemon_broker._CodexDaemonBroker(local)
        now = [time.monotonic()]
        def advance_unreachable_broker_pause(pause, deadline):
            now[0] += pause
        with patch.object(broker, "_become_owner_if_available", return_value=False), \
                patch.object(broker, "_call_owner", return_value=None), \
                patch.object(broker, "broker_running", return_value=False), \
                patch.object(codex_daemon_broker, "time", private_module_time(
                    codex_daemon_broker, monotonic=lambda: now[0])), \
                patch.object(broker, "_broker_pause_attach", side_effect=advance_unreachable_broker_pause,
                             create=True), \
                patch("spendguard.manage.token_operations.codex_broker_owner.ensure_codex_broker_owner_running"):
            result = broker.broker_run_warm(ADMISSION_TEST_PROMPT,
                                           admission_timeout=ADMISSION_TEST_BROKER_DEADLINE_S)
            self.assertEqual(result.get("reason"), "dispatch_saturated")
            self.assertAlmostEqual(result["waited_s"], ADMISSION_TEST_BROKER_DEADLINE_S)
            self.assertIs(broker.broker_ensure_running(), False)
        local.run_warm.assert_not_called()
        local.ensure_running.assert_not_called()

    def test_broker_missing_socket_has_bounded_attempts_and_named_refusal(self):
        local = Mock()
        broker = codex_daemon_broker._CodexDaemonBroker(local)
        real_socket = socket.socket
        attempts = []
        now = [time.monotonic()]
        pauses = []
        started = time.monotonic()

        def advance_missing_broker_pause(pause, deadline):
            pauses.append(pause)
            now[0] += pause

        def count_missing_broker_socket(*args, **kwargs):
            attempts.append(1)
            return real_socket(*args, **kwargs)

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(broker, "_become_owner_if_available", return_value=False), \
                patch.object(codex_daemon_broker, "_socket_path", return_value=Path(directory) / "absent"), \
                patch.object(codex_daemon_broker.socket, "socket", side_effect=count_missing_broker_socket), \
                patch.object(codex_daemon_broker, "time", private_module_time(
                    codex_daemon_broker, monotonic=lambda: now[0])), \
                patch.object(broker, "_broker_pause_attach", side_effect=advance_missing_broker_pause,
                             create=True), \
                patch("spendguard.manage.token_operations.codex_broker_owner.ensure_codex_broker_owner_running"):
            result = broker.broker_run_warm(ADMISSION_TEST_PROMPT,
                                           admission_timeout=ADMISSION_TEST_BROKER_DEADLINE_S)
        self.assertEqual(result.get("reason"), "dispatch_saturated")
        self.assertAlmostEqual(result["waited_s"], ADMISSION_TEST_BROKER_DEADLINE_S)
        self.assertEqual(len(attempts), len(pauses))
        self.assertGreater(min(pauses), 0)
        self.assertLess(time.monotonic() - started,
                        ADMISSION_TEST_BROKER_DEADLINE_S * ADMISSION_TEST_REAL_TIME_BUDGET_RATIO)
        smallest_pause = (codex_daemon_broker._CONNECT_BACKOFF_INITIAL_S
                          * codex_daemon_broker._BROKER_BACKOFF_JITTER_FLOOR)
        self.assertLessEqual(len(attempts), math.ceil(ADMISSION_TEST_BROKER_DEADLINE_S / smallest_pause) + 1)
        local.run_warm.assert_not_called()

    def test_missing_broker_cache_shares_probe_and_invalidates_on_creation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "broker.sock"
            connection = Mock()
            connection.connect.side_effect = FileNotFoundError()
            for _ in range(ADMISSION_TEST_BROKER_ATTEMPT_CAP):
                with self.assertRaises(codex_daemon_broker._BrokerOwnerAbsent):
                    codex_daemon_broker._connect_broker_with_missing_cache(connection, path)
            self.assertEqual(connection.connect.call_count, 1)
            path.touch()
            connection.connect.side_effect = None
            codex_daemon_broker._connect_broker_with_missing_cache(connection, path)
            self.assertEqual(connection.connect.call_count, 2)

    def test_refused_broker_without_owner_cache_invalidates_on_socket_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "broker.sock"
            path.touch()
            connection = Mock()
            connection.connect.side_effect = ConnectionRefusedError()
            for _ in range(ADMISSION_TEST_BROKER_ATTEMPT_CAP):
                with self.assertRaises(codex_daemon_broker._BrokerOwnerAbsent):
                    codex_daemon_broker._connect_broker_with_missing_cache(connection, path)
            self.assertEqual(connection.connect.call_count, 1)
            # Keep the old file so that its number cannot be reused: Linux can give a
            # new file the old number and, within one clock tick, the same change time.
            path.rename(path.with_suffix(".previous"))
            path.touch()
            connection.connect.side_effect = None
            codex_daemon_broker._connect_broker_with_missing_cache(connection, path)
            self.assertEqual(connection.connect.call_count, 2)

    def test_missing_broker_concurrent_callers_share_one_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "broker.sock"
            connection = Mock()
            connection.connect.side_effect = FileNotFoundError()

            def probe_missing_broker():
                with self.assertRaises(codex_daemon_broker._BrokerOwnerAbsent):
                    codex_daemon_broker._connect_broker_with_missing_cache(connection, path)

            with ThreadPoolExecutor(max_workers=ADMISSION_TEST_BROKER_ATTEMPT_CAP) as executor:
                list(executor.map(lambda _: probe_missing_broker(), range(ADMISSION_TEST_BROKER_ATTEMPT_CAP)))
            self.assertEqual(connection.connect.call_count, 1)

    def test_broker_owner_start_uses_separate_start_deadline(self):
        from spendguard.manage.token_operations import codex_broker_owner
        broker = codex_daemon_broker._CodexDaemonBroker(Mock())
        now = [time.monotonic()]
        launch_attempted = threading.Event()
        start_budgets = []

        def stalled_launchctl(*args, **kwargs):
            timeout = kwargs["timeout"]
            start_budgets.append(timeout)
            launch_attempted.set()
            raise subprocess.TimeoutExpired(args, timeout)

        def advance_owner_start_admission(pause, deadline):
            self.assertTrue(launch_attempted.wait(ADMISSION_TEST_WAIT_S))
            now[0] += pause

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(broker, "_become_owner_if_available", return_value=False), \
                patch.object(codex_daemon_broker, "_socket_path", return_value=Path(directory) / "absent"), \
                patch.object(codex_daemon_broker, "_ATTACH_TIMEOUT_S", ADMISSION_TEST_BROKER_DEADLINE_S), \
                patch.object(codex_daemon_broker, "_OWNER_START_TIMEOUT_S", ADMISSION_TEST_BROKER_DEADLINE_S), \
                patch.object(codex_broker_owner, "launchd_codex_broker_owner_supported", return_value=True), \
                patch.object(codex_broker_owner, "codex_broker_owner_plist_path", return_value=Path(directory)), \
                patch.object(Path, "is_file", return_value=True), \
                patch.object(codex_daemon_broker, "time", private_module_time(
                    codex_daemon_broker, monotonic=lambda: now[0])), \
                patch.object(broker, "_broker_pause_attach", side_effect=advance_owner_start_admission,
                             create=True), \
                patch.object(codex_broker_owner.host_scheduler, "run_host_scheduler_command", side_effect=stalled_launchctl):
            result = broker.broker_run_warm(ADMISSION_TEST_PROMPT,
                                           admission_timeout=ADMISSION_TEST_BROKER_DEADLINE_S)
        self.assertEqual(result.get("reason"), "dispatch_saturated")
        self.assertAlmostEqual(result["waited_s"], ADMISSION_TEST_BROKER_DEADLINE_S)
        self.assertTrue(start_budgets)
        self.assertLessEqual(max(start_budgets), ADMISSION_TEST_BROKER_DEADLINE_S)

    def test_broker_transient_connect_errors_back_off_and_stop_at_cap(self):
        local = Mock()
        broker = codex_daemon_broker._CodexDaemonBroker(local)
        connection = Mock()
        delays = []

        connection.connect.side_effect = ConnectionResetError()
        with patch.object(codex_daemon_broker.socket, "socket", return_value=connection), \
                patch.object(codex_daemon_broker, "_CONNECT_ATTEMPT_CAP", ADMISSION_TEST_BROKER_ATTEMPT_CAP), \
                patch.object(broker, "_broker_pause_attach", side_effect=lambda pause, deadline: delays.append(pause), create=True), \
                patch.object(codex_daemon_broker, "time",
                             private_module_time(codex_daemon_broker, sleep=delays.append)):
            self.assertIsNone(broker._call_owner({}))
        self.assertEqual(connection.connect.call_count, ADMISSION_TEST_BROKER_ATTEMPT_CAP)
        self.assertEqual(len(delays), ADMISSION_TEST_BROKER_ATTEMPT_CAP - 1)
        self.assertTrue(all(later > earlier for earlier, later in zip(delays, delays[1:])))

    def test_broker_attach_import_failure_is_actionable_and_distinct_from_unreachable(self):
        local = Mock()
        local.CALL_TIMEOUT_S = ADMISSION_TEST_WAIT_S
        local.STARTUP_TIMEOUT_S = ADMISSION_TEST_WAIT_S
        broker = codex_daemon_broker._CodexDaemonBroker(local)
        with patch.object(broker, "_become_owner_if_available", return_value=False), \
                patch.object(codex_daemon_broker.socket, "socket"), \
                patch.object(codex_daemon_broker, "_send_frame", side_effect=ImportError("missing attach client")):
            error = broker.broker_run_warm(ADMISSION_TEST_PROMPT)["error"]
        self.assertIn("stale/broken", error)
        self.assertIn("attach-client import failed: missing attach client", error)
        self.assertIn("pip install -e", error)
        self.assertNotIn("unreachable", error)
        local.run_warm.assert_not_called()

    def test_codex_fifo_bound_order_timeout_and_permit_reuse(self):
        bucket = _Bucket(ADMISSION_TEST_QUEUE_KEY, ADMISSION_TEST_POOL_SIZE, rpm=0,
                         max_waiters=ADMISSION_TEST_WAITER_COUNT)
        bucket.acquire(ADMISSION_TEST_WAIT_S)
        order = []
        errors = []

        def admission_ordered_waiter(index):
            try:
                bucket.acquire(ADMISSION_TEST_WAIT_S)
                order.append(index)
                bucket.release()
            except BaseException as exc:
                errors.append(exc)

        threads = []
        condition, _ = bucket._bounded_fifo
        try:
            for index in range(ADMISSION_TEST_WAITER_COUNT):
                thread = threading.Thread(target=admission_ordered_waiter, args=(index,), daemon=True)
                threads.append(thread)
                thread.start()
                with condition:
                    self.assertTrue(condition.wait_for(
                        lambda expected=index + 1: bucket.waiting == expected, ADMISSION_TEST_WAIT_S))
            with self.assertRaisesRegex(DispatchTimeout, "waiter limit"):
                bucket.acquire(ADMISSION_TEST_WAIT_S)
            self.assertEqual(bucket.waiting, ADMISSION_TEST_WAITER_COUNT)
        finally:
            bucket.release()
            for thread in threads:
                thread.join(ADMISSION_TEST_WAIT_S)
                self.assertFalse(thread.is_alive())
        self.assertFalse(errors, errors)
        self.assertEqual(order, list(range(ADMISSION_TEST_WAITER_COUNT)))
        bucket.acquire(ADMISSION_TEST_WAIT_S)
        with self.assertRaisesRegex(DispatchTimeout, "deadline"):
            bucket.acquire(ADMISSION_TEST_TURN_S)
        self.assertEqual(bucket.waiting, 0)
        bucket.release()
        bucket.acquire(ADMISSION_TEST_WAIT_S)
        bucket.release()
        self.assertEqual(bucket.in_flight, 0)

    def test_broker_sheds_excess_connections_and_releases_read_timeout_slot(self):
        settings = {"max_waiters": 0, "request_read_timeout_s": ADMISSION_TEST_READ_S,
                    "recycle_on_timeout": True}
        with patch.object(config, "codex_daemon_admission_settings", return_value=settings), \
                patch.object(config, "codex_daemon_pool_settings", return_value={"size": ADMISSION_TEST_POOL_SIZE}):
            local = Mock()
            broker = codex_daemon_broker._CodexDaemonBroker(local)
            first_server, first_client = socket.socketpair()
            excess_server, excess_client = socket.socketpair()
            broker._listener = Mock()
            broker._listener.accept.side_effect = [(first_server, None), (excess_server, None), OSError()]
            first_client.settimeout(ADMISSION_TEST_WAIT_S)
            excess_client.settimeout(ADMISSION_TEST_WAIT_S)
            try:
                codex_daemon_broker._send_frame(excess_client, {
                    "version": codex_daemon_broker._PROTOCOL_VERSION,
                    "method": "run_warm", "kwargs": {},
                })
                broker._serve_connections()
                refusal = codex_daemon_broker._receive_frame(excess_client)
                self.assertIn("waiter limit", refusal["result"]["error"])
                self.assertEqual(refusal["result"]["reason"], "dispatch_saturated")
                timed_out = codex_daemon_broker._receive_frame(first_client)
                self.assertIn("refused", timed_out["result"]["error"])
                # EOF follows handler cleanup, including release of its permit.
                self.assertEqual(first_client.recv(1), b"")
                self.assertTrue(broker._handler_slots.acquire(blocking=False))
                broker._handler_slots.release()
                local.run_warm.assert_not_called()
            finally:
                first_client.close()
                excess_client.close()
                first_server.close()
                excess_server.close()

    def test_broker_protocol_refusals_and_response_write_deadline(self):
        local = Mock()
        local.CALL_TIMEOUT_S = ADMISSION_TEST_WAIT_S
        local.STARTUP_TIMEOUT_S = ADMISSION_TEST_WAIT_S
        local.run_warm.return_value = dict(ADMISSION_TEST_REPLY)
        broker = codex_daemon_broker._CodexDaemonBroker(local)
        read_timeout = config.codex_daemon_admission_settings()["request_read_timeout_s"]
        for kwargs in ([], {"prompt": ADMISSION_TEST_PROMPT}):
            connection = Mock()
            request = {"version": codex_daemon_broker._PROTOCOL_VERSION, "method": "run_warm", "kwargs": kwargs}
            self.assertTrue(broker._handler_slots.acquire(blocking=False))
            with patch.object(codex_daemon_broker, "_receive_frame", return_value=request), \
                    patch.object(codex_daemon_broker, "_send_frame") as send:
                broker._serve_one(connection)
            self.assertEqual(connection.settimeout.call_args.args, (read_timeout,))
            result = send.call_args.args[1]["result"]
            if isinstance(kwargs, list):
                self.assertIn("invalid request refused", result["error"])
            else:
                self.assertEqual(result, ADMISSION_TEST_REPLY)
            connection.close.assert_called_once()
        connection = Mock()
        with patch.object(codex_daemon_broker.socket, "socket", return_value=connection), \
                patch.object(codex_daemon_broker, "_send_frame"), \
                patch.object(codex_daemon_broker, "_receive_frame", side_effect=ValueError("invalid frame")):
            self.assertIn("invalid response refused", broker._call_owner({})["error"])
        connection.close.assert_called()

    def test_broker_read_deadline_covers_header_and_body_despite_progress(self):
        connection = Mock()
        payload = b'{}'
        header = codex_daemon_broker._FRAME_HEADER.pack(len(payload))
        connection.recv.side_effect = [header, payload]
        started = time.monotonic()
        with patch.object(codex_daemon_broker, "time", private_module_time(
                codex_daemon_broker, monotonic=Mock(side_effect=[started, started + ADMISSION_TEST_WAIT_S]))):
            with self.assertRaisesRegex(TimeoutError, "request-read deadline"):
                codex_daemon_broker._receive_frame(connection, started + ADMISSION_TEST_READ_S)
        self.assertEqual(connection.recv.call_count, 1)

    def test_pool_watchdog_default_recovers_hung_live_worker_and_honors_optout(self):
        released = threading.Event()
        recovered = threading.Event()
        workers = []

        def admission_watchdog_factory():
            worker = SimpleNamespace(run_warm=Mock(return_value=dict(ADMISSION_TEST_REPLY)),
                                     ensure_running=Mock(return_value=object()), shutdown=Mock(),
                                     running=Mock(return_value=True),
                                     seconds_since_last_activity=lambda: ADMISSION_TEST_WAIT_S)
            if not workers:
                worker.run_warm.side_effect = lambda **kwargs: released.wait(ADMISSION_TEST_WAIT_S)
                worker.shutdown.side_effect = released.set
            else:
                worker.ensure_running.side_effect = lambda: recovered.set() or object()
            workers.append(worker)
            return worker

        read_admission_settings = config.codex_daemon_admission_settings

        def short_idle_admission_settings():
            return {**read_admission_settings(), "lease_idle_s": ADMISSION_TEST_IDLE_S}
        with patch.dict(os.environ, {}, clear=True), patch.object(config_store, "_cfg", return_value={}), \
                patch.object(config, "codex_daemon_admission_settings", side_effect=short_idle_admission_settings):
            pool = codex_daemon._CodexDaemonPool(admission_watchdog_factory, size=ADMISSION_TEST_POOL_SIZE)
            try:
                result = pool.run_warm(ADMISSION_TEST_PROMPT, timeout=ADMISSION_TEST_TURN_S)
                self.assertIn("no-progress deadline expired", result["error"])
                self.assertTrue(recovered.wait(ADMISSION_TEST_WAIT_S))
                self.assertTrue(workers[0].shutdown.called)
                self.assertEqual(pool.run_warm(ADMISSION_TEST_PROMPT), ADMISSION_TEST_REPLY)
                self.assertIs(workers[-1].run_warm.call_args.kwargs["recycle_on_timeout"], False)
                with patch.dict(os.environ, {"SPENDGUARD_CODEX_DAEMON_RECYCLE_ON_TIMEOUT": "false"}):
                    self.assertEqual(pool.run_warm(ADMISSION_TEST_PROMPT), ADMISSION_TEST_REPLY)
                    self.assertIs(workers[-1].run_warm.call_args.kwargs["recycle_on_timeout"], False)
                pool.run_warm(ADMISSION_TEST_PROMPT, recycle_on_timeout=False)
                self.assertIs(workers[-1].run_warm.call_args.kwargs["recycle_on_timeout"], False)
            finally:
                released.set()
                pool.shutdown()

    def test_pool_optout_pipe_write_obeys_admission_deadline_and_releases_slot(self):
        read_fd, write_fd = os.pipe()
        pipe = os.fdopen(write_fd, "wb", buffering=0)
        os.set_blocking(write_fd, False)
        try:
            while True:
                os.write(write_fd, ADMISSION_PIPE_FILL_BLOCK)
        except BlockingIOError:
            pass
        worker = codex_daemon._CodexDaemon()
        process = SimpleNamespace(stdin=pipe, pid=os.getpid())
        pool = codex_daemon._CodexDaemonPool(lambda: worker, size=ADMISSION_TEST_POOL_SIZE)
        write_waits = []
        recovery_started = threading.Event()
        starts = []

        def start_full_pipe_worker():
            starts.append(None)
            if len(starts) > 1:
                recovery_started.set()
            return process

        def refuse_full_pipe(_read, _write, _error, timeout):
            write_waits.append(timeout)
            return [], [], []

        try:
            with contextlib.ExitStack() as fixed_clock, \
                    patch.object(worker, "ensure_running", side_effect=start_full_pipe_worker), \
                    patch.object(worker, "shutdown"), patch.object(worker, "running", return_value=True), \
                    patch.object(worker, "_schedule_idle_shutdown"), \
                    patch("spendguard.manage.token_operations.warm_stdio_daemon.select.select",
                          side_effect=refuse_full_pipe):
                for module in (codex_daemon, dispatch, warm_stdio_daemon):
                    fixed_clock.enter_context(patch.object(
                        module, "time", private_module_time(module, monotonic=lambda: ADMISSION_TEST_WAIT_S)))
                result = pool.run_warm(ADMISSION_TEST_PROMPT, admission_timeout=ADMISSION_TEST_READ_S,
                                       recycle_on_timeout=False)
                self.assertTrue(recovery_started.wait(ADMISSION_TEST_WAIT_S))
            self.assertEqual(result.get("reason"), "dispatch_saturated")
            self.assertEqual(len(write_waits), 1)
            self.assertAlmostEqual(write_waits[0], ADMISSION_TEST_READ_S)
            with patch.object(worker, "run_warm", return_value=dict(ADMISSION_TEST_REPLY)):
                self.assertEqual(pool.run_warm(ADMISSION_TEST_PROMPT, recycle_on_timeout=False),
                                 ADMISSION_TEST_REPLY)
        finally:
            pool.shutdown()
            pipe.close()
            os.close(read_fd)

    def test_warm_recovery_does_not_hold_an_overflow_call(self):
        recovery_started = threading.Event()
        allow_recovery = threading.Event()
        recovered = threading.Event()

        def restart_unavailable_worker():
            if allow_recovery.is_set():
                recovered.set()
                return object()
            recovery_started.set()
            raise RuntimeError("offline worker")

        worker = SimpleNamespace(
            run_warm=Mock(side_effect=[{"error": "write timed out", "_recycle_worker": True},
                                      dict(ADMISSION_TEST_REPLY)]),
            ensure_running=Mock(side_effect=restart_unavailable_worker),
            shutdown=Mock(), running=Mock(return_value=True))
        healthy_worker = SimpleNamespace(run_warm=Mock(return_value=dict(ADMISSION_TEST_REPLY)),
                                        ensure_running=Mock(return_value=object()), shutdown=Mock(),
                                        running=Mock(return_value=True))
        workers = iter((worker, healthy_worker))
        pool = codex_daemon._CodexDaemonPool(lambda: next(workers), size=ADMISSION_TEST_RECOVERY_POOL_SIZE)
        try:
            pool.run_warm(ADMISSION_TEST_PROMPT, admission_timeout=ADMISSION_TEST_WAIT_S,
                          recycle_on_timeout=False)
            self.assertTrue(recovery_started.wait(ADMISSION_TEST_WAIT_S))
            started = time.monotonic()
            result = pool.run_warm(ADMISSION_TEST_PROMPT, admission_timeout=ADMISSION_TEST_BROKER_DEADLINE_S,
                                   recycle_on_timeout=False)
            self.assertEqual(result, ADMISSION_TEST_REPLY)
            self.assertLess(time.monotonic() - started, ADMISSION_TEST_BROKER_DEADLINE_S)
            self.assertEqual(worker.run_warm.call_count, 1)
            healthy_worker.run_warm.assert_called_once()
            self.assertEqual(pool._size, ADMISSION_TEST_RECOVERY_POOL_SIZE)
            allow_recovery.set()
            self.assertTrue(recovered.wait(ADMISSION_TEST_WAIT_S))
        finally:
            pool.shutdown()
            for recovery in tuple(pool._pool_recoveries):
                recovery.join(ADMISSION_TEST_WAIT_S)
                self.assertFalse(recovery.is_alive())

    def test_warm_full_pipe_expires_without_watchdog(self):
        read_fd, write_fd = os.pipe()
        pipe = os.fdopen(write_fd, "wb", buffering=0)
        os.set_blocking(write_fd, False)
        try:
            while True:
                os.write(write_fd, ADMISSION_PIPE_FILL_BLOCK)
        except BlockingIOError:
            pass
        worker = codex_daemon._CodexDaemon()
        process = SimpleNamespace(stdin=pipe, pid=os.getpid())
        finished = threading.Event()
        outcome = {}

        def invoke_full_pipe_turn():
            try:
                outcome["result"] = worker.run_warm(
                    ADMISSION_TEST_PROMPT, recycle_on_timeout=False,
                    admission_deadline=time.monotonic() + ADMISSION_TEST_READ_S)
            finally:
                finished.set()

        try:
            with patch.object(worker, "ensure_running", return_value=process), \
                    patch.object(worker, "_schedule_idle_shutdown"), \
                    ThreadPoolExecutor(max_workers=ADMISSION_TEST_POOL_SIZE) as executor:
                future = executor.submit(invoke_full_pipe_turn)
                expired = finished.wait(ADMISSION_TEST_BROKER_DEADLINE_S)
                if not expired:
                    os.close(read_fd)
                    read_fd = None
                future.result(timeout=ADMISSION_TEST_WAIT_S)
            self.assertTrue(expired, "full pipe outlived admission deadline")
            self.assertEqual(outcome["result"].get("reason"), "dispatch_saturated")
        finally:
            pipe.close()
            if read_fd is not None:
                os.close(read_fd)


if __name__ == "__main__":
    unittest.main()
