"""Launchd ownership for the host-wide Codex broker; consumers only start an existing declaration and attach."""
import os
import plistlib
import sys
import time

from ... import config
from ...launchd_labels import CODEX_BROKER_OWNER_LAUNCHD_LABEL
from ...platform import host_scheduler_boundary as host_scheduler


CODEX_BROKER_OWNER_ROLE = "codex-broker-owner"
CODEX_BROKER_OWNER_PLIST_SUFFIX = ".plist"
CODEX_BROKER_OWNER_LAUNCHD_DIRECTORY_PARTS = ("Library", "LaunchAgents")
CODEX_BROKER_OWNER_KICKSTART_TIMEOUT_S = 15
LAUNCHD_GUI_DOMAIN_TEMPLATE = "gui/%d"
CODEX_BROKER_OWNER_NUMBER_OF_FILES_SOFT_LIMIT = 4096


def run_declared_launchd_action(action_arguments, label, *, timeout_s=CODEX_BROKER_OWNER_KICKSTART_TIMEOUT_S):
    """Run one launchctl action against an explicitly declared label; never discovers by command line."""
    domain_label = "%s/%s" % (LAUNCHD_GUI_DOMAIN_TEMPLATE % os.getuid(), label)
    return host_scheduler.run_host_scheduler_command("launchctl", *action_arguments, domain_label, capture_output=True, text=True,
                          timeout=timeout_s)


def launchd_codex_broker_owner_supported():
    """Return whether this platform can supervise the dedicated broker owner."""
    return sys.platform == "darwin"


def codex_broker_owner_plist_path():
    return host_scheduler.host_scheduler_path(CODEX_BROKER_OWNER_LAUNCHD_LABEL + CODEX_BROKER_OWNER_PLIST_SUFFIX)


def codex_broker_owner_program_arguments():
    return [sys.executable, "-m", "spendguard.manage.token_operations.codex_broker_owner"]


class CodexBrokerOwnerInstallRefused(RuntimeError):
    """The caller cannot declare the host-wide broker owner."""


class CodexBrokerOwnerNotInstalled(RuntimeError):
    """No host-wide broker declaration is available to start."""


def install_codex_broker_owner_launchd(*, deployed_python, authority=None):
    """Write the package-owned KeepAlive job idempotently; never unload or kill an existing process."""
    host_scheduler.require_host_scheduler_authority(authority, interpreter=deployed_python)
    path = codex_broker_owner_plist_path()
    config.HOME.mkdir(parents=True, exist_ok=True)
    log_path = config.HOME / (CODEX_BROKER_OWNER_ROLE + ".log")
    document = {"Label": CODEX_BROKER_OWNER_LAUNCHD_LABEL,
                "ProgramArguments": codex_broker_owner_program_arguments(),
                "EnvironmentVariables": {"SPENDGUARD_HOME": str(config.HOME)},
                "RunAtLoad": True, "KeepAlive": True,
                "SoftResourceLimits": {"NumberOfFiles": CODEX_BROKER_OWNER_NUMBER_OF_FILES_SOFT_LIMIT},
                "StandardErrorPath": str(log_path), "StandardOutPath": str(log_path)}
    encoded = plistlib.dumps(document)
    try:
        current = path.read_bytes()
    except FileNotFoundError:
        current = None
    if current != encoded:
        host_scheduler.write_host_scheduler_bytes(path, encoded, authority, interpreter=deployed_python)
    return path


# The caller supplies one monotonic deadline for the entire attach sequence.
# Each launchctl subprocess gets only the time remaining, so two sequential
# commands cannot each consume the full client timeout. When there is no
# caller deadline, preserve the existing standalone owner-start timeout.
# Refuse to start another subprocess once the budget has expired; the caller
# can then report that the broker is unavailable without an untracked fallback.
def _codex_owner_remaining_timeout(deadline):
    if deadline is None:
        return CODEX_BROKER_OWNER_KICKSTART_TIMEOUT_S
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("codex broker owner startup deadline expired")
    return min(CODEX_BROKER_OWNER_KICKSTART_TIMEOUT_S, remaining)


def ensure_codex_broker_owner_running(*, deadline=None):
    """Start an existing declaration without modifying host configuration."""
    if not launchd_codex_broker_owner_supported():
        config.warn_once("[spendguard] dedicated codex broker owner requires launchd on this platform")
        return False
    path = codex_broker_owner_plist_path()
    if not path.is_file():
        raise CodexBrokerOwnerNotInstalled("codex broker owner not installed — run `spendguard deploy`")
    try:
        domain = LAUNCHD_GUI_DOMAIN_TEMPLATE % os.getuid()
        timeout_s = _codex_owner_remaining_timeout(deadline)
        host_scheduler.run_host_scheduler_command("launchctl", "bootstrap", domain, str(path), capture_output=True, text=True,
                       timeout=timeout_s)
        timeout_s = _codex_owner_remaining_timeout(deadline)
        result = run_declared_launchd_action(("kickstart",), CODEX_BROKER_OWNER_LAUNCHD_LABEL, timeout_s=timeout_s)
        return result.returncode == 0
    except Exception as exc:
        config.warn_once("[spendguard] dedicated codex broker owner could not be started: %s" % str(exc)[:160])
        return False


def run_codex_broker_owner_entrypoint():
    from spendguard.platform import platform_accessors as _platform_accessors
    from . import token_operations_accessors
    _platform_accessors.resolve_register_consumer(role=_platform_accessors.CONSUMER_ROLE_DAEMON,
                            supervision_mode=_platform_accessors.SUPERVISION_LAUNCHD,
                            supervision_ref=CODEX_BROKER_OWNER_LAUNCHD_LABEL)
    return 0 if token_operations_accessors.resolve_run_dedicated_codex_broker_owner() else 1


if __name__ == "__main__":
    raise SystemExit(run_codex_broker_owner_entrypoint())


from . import token_operations_accessors as _token_operations_accessors

_token_operations_accessors.set_run_declared_launchd_action_resolver(run_declared_launchd_action)
