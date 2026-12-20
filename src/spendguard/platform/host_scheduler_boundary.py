"""Single boundary for host scheduler declarations and scheduler commands.

Only operator command handlers may construct authority. Tests may obtain authority
through the redirect-only hook; the static boundary guard enforces that contract.
"""
import math
import os
from pathlib import Path
import shutil
import subprocess

from .. import config

HOST_SCHEDULER_REDIRECT_ENV = "SPENDGUARD_LAUNCHAGENTS_DIR"
HOST_SCHEDULER_DIRECTORY_PARTS = ("Library", "LaunchAgents")
HOST_SCHEDULER_CRONTAB_FILE = "crontab"
HOST_SCHEDULER_SOURCE_PROBE = "import pathlib, spendguard; print(pathlib.Path(spendguard.__file__).resolve().parent)"
HOST_SCHEDULER_PROGRAMS = frozenset(("launchctl", "crontab", "schtasks"))


class HostSchedulerMutationRefused(RuntimeError):
    """The caller lacks authority or a safe host installation context."""


class HostSchedulerExecutionRefused(HostSchedulerMutationRefused):
    """A redirected scheduler must never execute against the host domain."""


class HostSchedulerAuthority:
    """An explicit operator command's authorization to install host jobs."""

    def __init__(self, *, test_only=False):
        self.test_only = test_only


def configured_distribution_quarantine_home():
    """Return the configured spendguard home for quarantine ownership checks."""
    return Path(config.HOME).expanduser().resolve()


def canonical_spendguard_home():
    """Whether the configured and environment homes both identify the default home."""
    try:
        import pwd
        account_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    except (ImportError, KeyError, OSError) as exc:
        raise HostSchedulerMutationRefused("host installation refused: account home unavailable") from exc
    default = account_home / Path(config.DEFAULT_SPENDGUARD_HOME).name
    configured = Path(config.HOME).expanduser().resolve()
    override = os.environ.get("SPENDGUARD_HOME")
    return configured == default and (not override or Path(override).expanduser().resolve() == default)


def host_scheduler_redirect():
    """Return the explicitly redirected scheduler directory, if configured."""
    redirect = os.environ.get(HOST_SCHEDULER_REDIRECT_ENV)
    return Path(redirect).expanduser().resolve() if redirect else None


def test_host_scheduler_authority():
    """Mint test-only authority, but only while the scheduler is redirected."""
    if host_scheduler_redirect() is None:
        raise HostSchedulerMutationRefused("test scheduler authority refused: redirect is unset")
    return HostSchedulerAuthority(test_only=True)


def host_scheduler_path(filename):
    """Resolve a declaration inside the host or redirected LaunchAgents directory."""
    name = Path(filename)
    if name.name != str(name) or name.name in ("", ".", ".."):
        raise HostSchedulerMutationRefused("scheduler path refused: filename must be a single component")
    directory = host_scheduler_redirect() or Path.home().joinpath(*HOST_SCHEDULER_DIRECTORY_PARTS)
    return directory / name


def require_host_scheduler_authority(authority, interpreter=None):
    """Refuse unauthorised, noncanonical, or different-source scheduler writes."""
    if not isinstance(authority, HostSchedulerAuthority):
        raise HostSchedulerMutationRefused("host scheduler mutation refused: operator authority required")
    if authority.test_only and host_scheduler_redirect() is None:
        raise HostSchedulerMutationRefused("host scheduler mutation refused: test authority requires redirect")
    require_host_installation_consistency(interpreter, allow_redirect=True)


def require_host_installation_consistency(interpreter=None, *, allow_redirect=False):
    """Refuse ambient home or interpreter mismatches before automatic installations."""
    if not (allow_redirect and host_scheduler_redirect() is not None) and not canonical_spendguard_home():
        raise HostSchedulerMutationRefused("host scheduler mutation refused: non-canonical spendguard home")
    if interpreter is not None:
        expected = Path(__file__).resolve().parent.parent
        try:
            probe = subprocess.run([str(interpreter), "-c", HOST_SCHEDULER_SOURCE_PROBE],
                                   capture_output=True, text=True, check=True)
            observed = Path(probe.stdout.strip()).resolve()
        except (OSError, subprocess.SubprocessError) as exc:
            raise HostSchedulerMutationRefused("host scheduler mutation refused: interpreter source probe failed") from exc
        if observed != expected:
            raise HostSchedulerMutationRefused("host scheduler mutation refused: interpreter source tree differs")


def _validated_host_scheduler_path(path):
    """Prevent redirect escape and accidental writes outside LaunchAgents."""
    target = Path(path)
    directory = host_scheduler_redirect() or Path.home().joinpath(*HOST_SCHEDULER_DIRECTORY_PARTS).resolve()
    if target.parent.resolve() != directory.resolve() or target.is_symlink():
        raise HostSchedulerMutationRefused("host scheduler mutation refused: path outside scheduler directory")
    return target


def read_host_scheduler_bytes_if_present(path):
    """Read an existing scheduler declaration, or return None if absent."""
    try:
        return _validated_host_scheduler_path(path).read_bytes()
    except FileNotFoundError:
        return None


def write_host_scheduler_bytes(path, data, authority, interpreter=None):
    """Write declaration bytes after validating authority, destination and interpreter."""
    require_host_scheduler_authority(authority, interpreter)
    target = _validated_host_scheduler_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def remove_host_scheduler_path(path, authority):
    """Remove a declaration only through the host scheduler boundary."""
    require_host_scheduler_authority(authority)
    _validated_host_scheduler_path(path).unlink()


def copy_host_scheduler_path(source, destination, authority):
    """Copy a scheduler declaration or backup without leaving its scheduler directory."""
    require_host_scheduler_authority(authority)
    return shutil.copy2(_validated_host_scheduler_path(source), _validated_host_scheduler_path(destination))


def run_host_scheduler_command(program, *arguments, **kwargs):
    """Run a scheduler read or action; redirect categorically prohibits execution."""
    if program not in HOST_SCHEDULER_PROGRAMS:
        raise ValueError("unknown host scheduler program")
    if host_scheduler_redirect() is not None:
        raise HostSchedulerExecutionRefused("host scheduler execution refused: redirect is active")
    return subprocess.run([program, *arguments], **kwargs)


def read_launchd_job_print(uid, label, timeout):
    """Read one launchd job with a fixed, bounded, non-mutating command."""
    # The program and verb are fixed here: callers supply only the job target,
    # never command options. Keeping the target in one argv element prevents
    # a label from becoming a separate scheduler operation or shell command.
    # The shared runner also refuses all execution under a redirected scheduler,
    # so test installations cannot accidentally inspect the real host domain.
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("launchd read timeout must be positive")
    return run_host_scheduler_command("launchctl", "print", f"gui/{uid}/{label}",
                                      capture_output=True, text=True, timeout=timeout, check=False)
