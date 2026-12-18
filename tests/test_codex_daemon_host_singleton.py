"""F3 guard: two processes share one warm app-server through the host broker, without signalling its live pid."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-codex-daemon-host-singleton-")
import multiprocessing
import os
from unittest.mock import patch
import pathlib
import socket
import sys
import tempfile
import threading
import time

TEST_ISOLATION_ENVIRONMENT_KEY = "SPENDGUARD_TEST_ISOLATED"
SPENDGUARD_HOME_ENVIRONMENT_KEY = "SPENDGUARD_HOME"
NO_AUTOINSTALL_ENVIRONMENT_KEY = "SPENDGUARD_NO_AUTOINSTALL"
TEST_HOME_PREFIX = "sg-"

if os.environ.get(TEST_ISOLATION_ENVIRONMENT_KEY) != "1":
    isolated_environment = dict(os.environ)
    isolated_environment[TEST_ISOLATION_ENVIRONMENT_KEY] = "1"
    isolated_environment[SPENDGUARD_HOME_ENVIRONMENT_KEY] = tempfile.mkdtemp(prefix=TEST_HOME_PREFIX)
    isolated_environment[NO_AUTOINSTALL_ENVIRONMENT_KEY] = "1"
    os.execve(sys.executable, [sys.executable, __file__], isolated_environment)

from spendguard import config  # noqa: E402
from _runner_budget_calibration import effective_runner_budget_scale  # noqa: E402

SINGLETON_PROCESS_BUDGET_S = 60
SINGLETON_OWNER_WAIT_MULTIPLIER = 3
SINGLETON_REPORT_BUDGET_S = 10
SINGLETON_SIMULATED_CONTENDER_COMPLETION_S = 11

os.environ["SPENDGUARD_CODEX_DAEMON_POOL_SIZE"] = "1"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

FAKE_CODEX = pathlib.Path(__file__).with_name("fake_codex_app_server.py").resolve()
os.environ["SPENDGUARD_CODEX_BIN"] = str(FAKE_CODEX)

_SOCKETPAIR_OWNER = None
_SOCKETPAIR_CLIENT = None


def _simulate_platform_without_launchd_owner():
    from spendguard import codex_broker_owner
    codex_broker_owner.launchd_codex_broker_owner_supported = lambda: False


class _SocketPairConnection:
    def __init__(self, endpoint):
        self._endpoint = endpoint

    def settimeout(self, timeout):
        self._endpoint.settimeout(timeout)

    def connect(self, path):
        return None

    def fileno(self):
        return self._endpoint.fileno()

    def recv(self, size, flags=0):
        return self._endpoint.recv(size, flags)

    def sendall(self, payload):
        self._endpoint.sendall(payload)

    def close(self):
        self._endpoint.close()


class _SocketPairListener:
    def __init__(self, endpoint):
        self._endpoint = endpoint
        self._accepted = False
        self._lock = threading.Lock()

    def bind(self, path):
        return None

    def listen(self):
        return None

    def settimeout(self, timeout):
        return None

    def accept(self):
        with self._lock:
            if not self._accepted:
                self._accepted = True
                return _SocketPairConnection(self._endpoint), None
        time.sleep(0.02)
        raise socket.timeout()

    def close(self):
        return None


def _install_socketpair_transport(owner):
    endpoint = _SOCKETPAIR_OWNER if owner else _SOCKETPAIR_CLIENT
    first = True

    def unix_socket(family, kind):
        nonlocal first
        assert family == socket.AF_UNIX, family
        assert kind == socket.SOCK_STREAM, kind
        if owner and first:
            first = False
            return _SocketPairListener(endpoint)
        return _SocketPairConnection(endpoint)

    socket.socket = unix_socket


def _owner(ready, stop, reports, use_socketpair, shutdown_started=None):
    _simulate_platform_without_launchd_owner()
    from spendguard import codex_daemon
    from spendguard import warm_stdio_daemon
    if use_socketpair:
        _install_socketpair_transport(owner=True)

    real_popen = warm_stdio_daemon.subprocess.Popen

    def counted_popen(*args, **kwargs):
        reports.put(("spawn", os.getpid()))
        return real_popen(*args, **kwargs)

    warm_stdio_daemon.subprocess.Popen = counted_popen
    result = codex_daemon.run_warm("owner")
    reports.put(("owner_result", result))
    ready.set()
    try:
        assert stop.wait(SINGLETON_PROCESS_BUDGET_S * SINGLETON_OWNER_WAIT_MULTIPLIER
                         * effective_runner_budget_scale()), "owner timed out waiting for contender completion"
    finally:
        if shutdown_started is not None:
            shutdown_started.set()
        codex_daemon.shutdown()


def _client(ready, reports, use_socketpair):
    assert ready.wait(SINGLETON_PROCESS_BUDGET_S * effective_runner_budget_scale()), "client timed out waiting for owner readiness"
    _simulate_platform_without_launchd_owner()
    from spendguard import codex_daemon
    from spendguard import warm_stdio_daemon
    if use_socketpair:
        _install_socketpair_transport(owner=False)

    attempts = {"popen": 0, "os_kill": 0, "terminate": 0, "kill": 0}

    def forbidden_popen(*args, **kwargs):
        attempts["popen"] += 1
        raise AssertionError("attaching client attempted to spawn an app-server")

    def forbidden_os_kill(*args, **kwargs):
        attempts["os_kill"] += 1
        raise AssertionError("attaching client attempted to signal a live pid")

    def forbidden_terminate(*args, **kwargs):
        attempts["terminate"] += 1
        raise AssertionError("attaching client attempted to terminate a live app-server")

    def forbidden_kill(*args, **kwargs):
        attempts["kill"] += 1
        raise AssertionError("attaching client attempted to kill a live app-server")

    popen_class = warm_stdio_daemon.subprocess.Popen
    popen_class.terminate = forbidden_terminate
    popen_class.kill = forbidden_kill
    warm_stdio_daemon.subprocess.Popen = forbidden_popen
    os.kill = forbidden_os_kill
    result = codex_daemon.run_warm("client")
    reports.put(("client_result", result))
    reports.put(("attach_attempts", attempts))


@patch.dict(os.environ)
def test_two_host_attempts_share_one_warm_daemon_without_signals():
    os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
    global _SOCKETPAIR_OWNER, _SOCKETPAIR_CLIENT
    use_socketpair = True
    context = multiprocessing.get_context("fork" if use_socketpair else "spawn")
    if use_socketpair:
        _SOCKETPAIR_OWNER, _SOCKETPAIR_CLIENT = socket.socketpair()
    ready = context.Event()
    stop = context.Event()
    shutdown_started = context.Event()
    reports = context.Queue()
    owner = context.Process(target=_owner, args=(ready, stop, reports, use_socketpair, shutdown_started))
    client = context.Process(target=_client, args=(ready, reports, use_socketpair))
    budget = SINGLETON_PROCESS_BUDGET_S * effective_runner_budget_scale()
    try:
        owner.start()
        client.start()
        client.join(budget)
        assert client.exitcode == 0, f"client still running or failed: exitcode={client.exitcode}"
        stop.set()
        owner.join(budget)
        owner_phase = "shutting down" if shutdown_started.is_set() else "waiting for contender completion"
        assert owner.exitcode == 0, f"owner {owner_phase}: exitcode={owner.exitcode}"
        messages = [reports.get(timeout=SINGLETON_REPORT_BUDGET_S * effective_runner_budget_scale()) for _ in range(4)]
    finally:
        stop.set()
        if owner.pid is not None:
            owner.join(budget)
        for process in (client, owner):
            if process.pid is not None:
                if process.is_alive():
                    process.terminate()
                process.join()
        if use_socketpair:
            _SOCKETPAIR_OWNER.close()
            _SOCKETPAIR_CLIENT.close()
        reports.close()
        reports.join_thread()
    spawns = [message for message in messages if message[0] == "spawn"]
    owner_result = next(message[1] for message in messages if message[0] == "owner_result")
    client_result = next(message[1] for message in messages if message[0] == "client_result")
    attempts = next(message[1] for message in messages if message[0] == "attach_attempts")
    assert len(spawns) == 1, messages
    assert owner_result["text"] == "reply:owner", owner_result
    assert client_result["text"] == "reply:client", client_result
    assert attempts == {"popen": 0, "os_kill": 0, "terminate": 0, "kill": 0}, attempts


def test_owner_reports_contender_completion_timeout():
    from unittest.mock import Mock
    from spendguard import codex_daemon, codex_broker_owner, warm_stdio_daemon

    ready, stop, reports = Mock(), Mock(), Mock()
    stop.wait.return_value = False
    with patch.object(codex_broker_owner, "launchd_codex_broker_owner_supported"), \
            patch.object(warm_stdio_daemon.subprocess, "Popen"), \
            patch.object(codex_daemon, "run_warm"), patch.object(codex_daemon, "shutdown") as shutdown:
        try:
            _owner(ready, stop, reports, False)
        except AssertionError as error:
            assert str(error) == "owner timed out waiting for contender completion"
        else:
            raise AssertionError("owner ignored the contender completion timeout")
        shutdown.assert_called_once()


def test_owner_waits_for_slow_contender_before_shutdown():
    from unittest.mock import Mock
    from spendguard import codex_daemon, codex_broker_owner, warm_stdio_daemon

    class ContenderCompletionEvent:
        released = False

        def wait(self, timeout):
            self.released = timeout >= SINGLETON_SIMULATED_CONTENDER_COMPLETION_S
            return self.released

    stop = ContenderCompletionEvent()

    def check_contender_released_before_shutdown():
        assert stop.released, "owner shut down before contender completed"

    with patch.object(codex_broker_owner, "launchd_codex_broker_owner_supported"), \
            patch.object(warm_stdio_daemon.subprocess, "Popen"), \
            patch.object(codex_daemon, "run_warm"), \
            patch.object(codex_daemon, "shutdown", side_effect=check_contender_released_before_shutdown) as shutdown:
        _owner(Mock(), stop, Mock(), False)
        shutdown.assert_called_once()


if __name__ == "__main__":
    test_two_host_attempts_share_one_warm_daemon_without_signals()
    test_owner_reports_contender_completion_timeout()
    test_owner_waits_for_slow_contender_before_shutdown()
    print("PASS test_two_host_attempts_share_one_warm_daemon_without_signals")
