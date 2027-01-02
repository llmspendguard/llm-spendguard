"""Anti-amnesia guards for dedicated Codex broker ownership. Offline: no socket bind, launchd, or app-server."""
import os
import importlib
import pathlib
import plistlib
import sys

from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix=__name__)
import tempfile
from unittest.mock import patch


if os.environ.get("SPENDGUARD_TEST_ISOLATED") != "1":
    isolated_home = tempfile.mkdtemp(prefix="sg-codex-owner-")
    isolated_environment = dict(os.environ)
    isolated_environment["SPENDGUARD_TEST_ISOLATED"] = "1"
    isolated_environment["SPENDGUARD_HOME"] = isolated_home
    isolated_environment["SPENDGUARD_NO_AUTOINSTALL"] = "1"
    os.execve(sys.executable, [sys.executable, __file__], isolated_environment)

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

codex_broker_owner = importlib.import_module("spendguard.manage.token_operations.codex_broker_owner")
codex_daemon_broker = importlib.import_module("spendguard.manage.token_operations.codex_daemon_broker")
warm_stdio_daemon = importlib.import_module("spendguard.manage.token_operations.warm_stdio_daemon")
from _script_checks import record_script_check  # noqa: E402


failures = []


class OfflinePool:
    CALL_TIMEOUT_S = 1
    STARTUP_TIMEOUT_S = 1

    def __init__(self):
        self.starts = 0

    def ensure_running(self):
        self.starts += 1
        return object()

    def pool_start_warming(self):
        self.starts += 1

    def running(self):
        return False

    def shutdown(self):
        return None


def _simulate_dedicated_owner_test_platform(launchd_owner_supported):
    codex_broker_owner.launchd_codex_broker_owner_supported = lambda: launchd_owner_supported


class OfflineDedicatedOwnerListener:
    def bind(self, _path):
        return None

    def listen(self):
        return None

    def settimeout(self, _timeout):
        return None

    def close(self):
        return None


class OfflineDedicatedOwnerServerThread:
    def __init__(self, **_kwargs):
        pass

    def start(self):
        return None


class OfflineDedicatedOwnerRoleLock:
    def __init__(self, ownership_state):
        self._ownership_state = ownership_state

    def __enter__(self):
        if self._ownership_state["acquired"]:
            return False
        self._ownership_state["acquired"] = True
        return True

    def __exit__(self, _exc_type, _exc_value, _traceback):
        return None


# A consumer with no owner must request launchd ownership and must never build its local pool.
_simulate_dedicated_owner_test_platform(launchd_owner_supported=True)
consumer_pool = OfflinePool()
consumer = codex_daemon_broker._CodexDaemonBroker(consumer_pool)
owner_requests = []
codex_broker_owner.ensure_codex_broker_owner_running = lambda **kwargs: owner_requests.append(True) or True
consumer.broker_running = lambda: len(owner_requests) > 0
record_script_check(failures, "consumer requests owner and attaches", consumer.broker_ensure_running() is True)
record_script_check(failures, "consumer never builds local pool", consumer_pool.starts == 0)

# Owner authority is exact PID+create-time marker identity; a healthy second start reuses the existing role.
owner_pool = OfflinePool()
owner_marker = warm_stdio_daemon._warm_owner_marker_env(codex_daemon_broker.CODEX_BROKER_OWNER_LANE)
owner = codex_daemon_broker._CodexDaemonBroker(owner_pool, owner_marker=owner_marker)
owner._owner_pid = os.getpid()
owner._listener = object()
record_script_check(failures, "matching marker recognizes existing owner", owner._become_owner_if_available() is True)
record_script_check(failures, "second owner start is a no-op", owner_pool.starts == 0)
wrong_marker = dict(owner_marker)
wrong_marker[warm_stdio_daemon.WARM_OWNER_BOOT_ENV] = "0"
wrong_owner = codex_daemon_broker._CodexDaemonBroker(OfflinePool(), owner_marker=wrong_marker)
record_script_check(failures, "mismatched marker cannot own", wrong_owner._become_owner_if_available() is False)

# Without a dedicated launchd owner, one markerless facade may build and a second shares that owner.
_simulate_dedicated_owner_test_platform(launchd_owner_supported=False)
fallback_owner_pool = OfflinePool()
fallback_consumer_pool = OfflinePool()
fallback_owner = codex_daemon_broker._CodexDaemonBroker(fallback_owner_pool)
fallback_consumer = codex_daemon_broker._CodexDaemonBroker(fallback_consumer_pool)
fallback_ownership_state = {"acquired": False}


def offline_dedicated_owner_role_lock(_lock_name):
    return OfflineDedicatedOwnerRoleLock(fallback_ownership_state)


with (patch.object(codex_daemon_broker.config, "single_instance_lock", offline_dedicated_owner_role_lock),
      patch.object(codex_daemon_broker.socket, "socket", return_value=OfflineDedicatedOwnerListener()),
      patch.object(codex_daemon_broker.threading, "Thread", OfflineDedicatedOwnerServerThread)):
    fallback_owner_acquired = fallback_owner._become_owner_if_available()
    fallback_consumer.broker_running = lambda: fallback_owner_acquired
    fallback_consumer_attached = fallback_consumer.broker_ensure_running()

record_script_check(failures, "markerless non-launchd consumer can own", fallback_owner_acquired is True)
record_script_check(failures, "non-launchd consumers share one local pool",
                    fallback_consumer_attached is True
                    and fallback_owner_pool.starts == 1
                    and fallback_consumer_pool.starts == 0)

# Unknown owner identity is never proof of death; only a missing PID or recycled identity can be reaped.
original_process = warm_stdio_daemon.psutil.Process
class UnknownIdentityProcess:
    def __init__(self, _pid):
        pass

    def create_time(self):
        raise PermissionError("identity unavailable")


warm_stdio_daemon.psutil.Process = UnknownIdentityProcess
record_script_check(failures, "unknown owner is not dead",
                    warm_stdio_daemon._warm_owner_provably_dead(os.getpid(), owner_marker.get(
                        warm_stdio_daemon.WARM_OWNER_BOOT_ENV)) is False)
warm_stdio_daemon.psutil.Process = original_process

with tempfile.TemporaryDirectory(prefix="sg-codex-owner-plist-") as plist_root:
    plist_home = pathlib.Path(plist_root)
    with (patch.dict(os.environ, {codex_broker_owner.host_scheduler.HOST_SCHEDULER_REDIRECT_ENV: str(plist_home)}),
          patch.object(codex_broker_owner.config, "DEFAULT_SPENDGUARD_HOME", codex_broker_owner.config.HOME)):
        first_path = codex_broker_owner.install_codex_broker_owner_launchd(deployed_python=sys.executable, authority=codex_broker_owner.host_scheduler.test_host_scheduler_authority())
        first_bytes = first_path.read_bytes()
        first_mtime = first_path.stat().st_mtime_ns
        second_path = codex_broker_owner.install_codex_broker_owner_launchd(deployed_python=sys.executable, authority=codex_broker_owner.host_scheduler.test_host_scheduler_authority())
    plist_document = plistlib.loads(first_bytes)
    record_script_check(failures, "broker plist propagates configured spendguard home",
                        plist_document.get("EnvironmentVariables", {}).get("SPENDGUARD_HOME")
                        == str(codex_broker_owner.config.HOME))
    record_script_check(failures, "broker plist sets named fd ceiling",
                        plist_document["SoftResourceLimits"]["NumberOfFiles"]
                        == codex_broker_owner.CODEX_BROKER_OWNER_NUMBER_OF_FILES_SOFT_LIMIT)
    record_script_check(failures, "broker plist reinstall is idempotent",
                        second_path.read_bytes() == first_bytes and second_path.stat().st_mtime_ns == first_mtime)

with tempfile.TemporaryDirectory(prefix="sg-codex-client-plist-") as client_root:
    client_plist = pathlib.Path(client_root) / (codex_broker_owner.CODEX_BROKER_OWNER_LAUNCHD_LABEL + ".plist")
    original_plist = b"existing host declaration"
    client_plist.write_bytes(original_plist)
    with (patch.object(codex_broker_owner, "codex_broker_owner_plist_path", return_value=client_plist),
          patch.object(codex_broker_owner, "launchd_codex_broker_owner_supported", return_value=True),
          patch.object(codex_broker_owner.host_scheduler, "run_host_scheduler_command")):
        importlib.reload(codex_broker_owner)
        with (patch.object(codex_broker_owner, "codex_broker_owner_plist_path", return_value=client_plist),
              patch.object(codex_broker_owner, "launchd_codex_broker_owner_supported", return_value=True)):
            missing_socket_client = codex_daemon_broker._CodexDaemonBroker(OfflinePool())
            missing_socket_client._become_owner_if_available = lambda: False
            missing_socket_client._call_owner = lambda *args, **kwargs: None
            with (patch.object(missing_socket_client, "_call_owner", side_effect=[None, {"text": "offline client fixture"}]) as client_attach,
                  patch.object(missing_socket_client, "_broker_pause_attach", create=True)):
                client_attach_result = missing_socket_client.broker_run_warm("offline client fixture")
            record_script_check(failures, "client attaches after requesting owner startup",
                                client_attach.call_count == 2 and client_attach_result.get("text") == "offline client fixture")
    record_script_check(failures, "client leaves host plist byte-identical", client_plist.read_bytes() == original_plist)
    with patch.dict(os.environ, {codex_broker_owner.host_scheduler.HOST_SCHEDULER_REDIRECT_ENV: ""}):
        try:
            codex_broker_owner.install_codex_broker_owner_launchd(
                deployed_python=sys.executable, authority=codex_broker_owner.host_scheduler.HostSchedulerAuthority())
        except codex_broker_owner.host_scheduler.HostSchedulerMutationRefused as refusal:
            refused = "non-canonical" in str(refusal)
        else:
            refused = False
    record_script_check(failures, "installer refuses non-canonical home", refused)
    with (patch.dict(os.environ, {codex_broker_owner.host_scheduler.HOST_SCHEDULER_REDIRECT_ENV: str(client_root)}),
          patch.object(codex_broker_owner, "codex_broker_owner_plist_path", return_value=client_plist)):
        try:
            codex_broker_owner.install_codex_broker_owner_launchd(
                deployed_python=client_plist, authority=codex_broker_owner.host_scheduler.test_host_scheduler_authority())
        except codex_broker_owner.host_scheduler.HostSchedulerMutationRefused as refusal:
            wrong_python_refused = "interpreter" in str(refusal)
        else:
            wrong_python_refused = False
    record_script_check(failures, "installer refuses a different interpreter", wrong_python_refused)
    client_plist.unlink()
    with (patch.object(codex_broker_owner, "codex_broker_owner_plist_path", return_value=client_plist),
          patch.object(codex_broker_owner, "launchd_codex_broker_owner_supported", return_value=True)):
        missing_error = missing_socket_client.broker_run_warm("offline client fixture")
    record_script_check(failures, "missing declaration reports deployment command",
                        "not installed" in missing_error.get("error", "")
                        and "spendguard deploy" in missing_error.get("error", ""))

print("\n%s test_dedicated_codex_broker_owner: %d failure(s)" %
      ("[FAIL]" if failures else "OK", len(failures)))
raise SystemExit(1 if failures else 0)
