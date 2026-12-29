"""Bounded termination for process groups owned by spendguard session leaders."""
import os
import json

import psutil
import signal
import subprocess
import sys
import time
import threading

from .lane_orphan_provenance import LANE_OWNER_MARKER_ENV, record_owned_lane_group
PROCESS_GROUP_LIVENESS_PROBE_SIGNAL = 0
PROCESS_GROUP_FORCE_KILL_SIGNAL = getattr(signal, "SIGKILL", signal.SIGTERM)
LANE_GROUP_TERMINATE_GRACE_S = 1.0
LANE_GROUP_FORCE_GRACE_S = 1.0
LANE_GROUP_POLL_INTERVAL_S = 0.05
def process_group_has_only_zombies(process_group_id):
    """Prove that no live member remains, tolerating processes disappearing during the scan."""
    found_zombie = False
    try:
        for process in psutil.process_iter(["pid", "status"]):
            try:
                if os.getpgid(process.pid) == process_group_id:
                    if process.info["status"] != psutil.STATUS_ZOMBIE:
                        return False
                    found_zombie = True
            except (ProcessLookupError, psutil.NoSuchProcess):
                continue
    except (OSError, psutil.Error):
        return False
    # A successful Linux killpg probe requires positive membership evidence: an
    # empty scan can race with enumeration or refer to an unrelated group ID.
    # Preserve Darwin's existing EPERM/disappearing-member interpretation.
    return found_zombie or not sys.platform.startswith("linux")


def observed_process_group_id(process_id):
    """Resolve a process group through the shared platform boundary."""
    return os.getpgid(process_id)


def signal_owned_process_group(process_group_id, termination_signal):
    """Signal an already verified owned process group."""
    os.killpg(process_group_id, termination_signal)


def owned_process_group_alive(process_group_id):
    """Treat permission denial as alive unless a complete scan proves otherwise."""
    try:
        os.killpg(process_group_id, PROCESS_GROUP_LIVENESS_PROBE_SIGNAL)
    except ProcessLookupError:
        return False
    except PermissionError:
        return not process_group_has_only_zombies(process_group_id)
    return not (sys.platform.startswith("linux") and process_group_has_only_zombies(process_group_id))


def process_group_gone_after_permission_denied(process_group_id, owned_child):
    """Reap our child and establish whether a denied group contains no live members."""
    if owned_child is not None:
        owned_child.poll()
    try:
        os.killpg(process_group_id, PROCESS_GROUP_LIVENESS_PROBE_SIGNAL)
    except ProcessLookupError:
        return True
    except PermissionError:
        return process_group_has_only_zombies(process_group_id)
    except OSError:
        return False
    return False


def spawn_recorded_lane_process(command, *, lane, kind="one-shot", workdir=None, owning_journal=None,
                                admit_spawn=None, **kwargs):
    """Spawn a session leader with durable and inherited owner provenance.

    The work kind selects a separate measured memory history for one-shot calls and agent jobs.
    owning_journal ({"state_path", "terminal_states"}) names a journal that adopts this process as its owner,
    so the group stays owned after a short-lived launcher exits and until that journal is terminal.
    """
    from .dispatch import machine_guard_for_lane_program, release_lane_program_memory_when_exited
    child_env = dict(kwargs.pop("env", None) or os.environ)
    owner_created = psutil.Process(os.getpid()).create_time()
    child_env[LANE_OWNER_MARKER_ENV] = json.dumps({"pid": os.getpid(),
        "create_time": owner_created, "psutil_version": psutil.__version__})
    guard = machine_guard_for_lane_program()
    if not guard.reserve_machine_memory(float("inf"), plan=lane, kind=kind,
                                        owner_created=owner_created):
        from .dispatch import DispatchTimeout
        raise DispatchTimeout(guard.wait_reason or "machine memory admission unavailable for plan program")
    try:
        if admit_spawn is None:
            child = subprocess.Popen(command, env=child_env, **kwargs)
        else:
            child = admit_spawn(subprocess.Popen, command, env=child_env, **kwargs)
    except BaseException:
        guard.free_machine_memory()
        raise
    try:
        record_owned_lane_group(child, lane, workdir, owning_journal=owning_journal)
    except BaseException:
        child.kill()
        child.wait()
        guard.free_machine_memory()
        raise
    reservation = guard.take_machine_memory_reservation(child)
    watcher = threading.Thread(target=release_lane_program_memory_when_exited,
                     args=(child, guard, reservation), daemon=True)
    guard.track_machine_memory_watcher(watcher)
    watcher.start()
    return child


def run_owned_lane_subprocess(command, *, on_started=None, input=None, timeout=None,
                              capture_output=False, check=False, **kwargs):
    """Run a lane in its own session; reap its entire group on timeout or cancellation."""
    if capture_output:
        if "stdout" in kwargs or "stderr" in kwargs:
            raise ValueError("capture_output cannot be combined with stdout or stderr")
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if input is not None:
        if "stdin" in kwargs:
            raise ValueError("input cannot be combined with stdin")
        kwargs["stdin"] = subprocess.PIPE
    kwargs["start_new_session"] = True
    child = spawn_recorded_lane_process(command, lane=os.path.basename(command[0]),
                                        workdir=kwargs.get("cwd"), **kwargs)
    try:
        if on_started is not None:
            on_started(child.pid)
        stdout, stderr = child.communicate(input=input, timeout=timeout)
    except BaseException:
        reaped = reap_process_group_bounded(
            child.pid, LANE_GROUP_TERMINATE_GRACE_S, LANE_GROUP_FORCE_GRACE_S,
            LANE_GROUP_POLL_INTERVAL_S, "lane subprocess cleanup", emit_warning=lambda message: print(message, file=sys.stderr),
            owned_child=child)
        if reaped:
            child.wait()
        raise
    completed = subprocess.CompletedProcess(command, child.returncode, stdout, stderr)
    if check:
        completed.check_returncode()
    return completed


def reap_process_group_bounded(process_group_id, terminate_grace_s, force_kill_grace_s,
                               poll_interval_s, warning_context, *, emit_warning,
                               force_immediately=False, owned_child=None, require_signal=False):
    """Terminate an owned process group and return only after it is gone or a named bound expires.

    The caller must establish ownership before passing a group id.  A failed liveness probe is treated as alive:
    inability to prove that every descendant exited must remain visible to the operator.
    """
    signals_and_bounds = (
        ((PROCESS_GROUP_FORCE_KILL_SIGNAL, force_kill_grace_s),) if force_immediately else
        ((signal.SIGTERM, terminate_grace_s), (PROCESS_GROUP_FORCE_KILL_SIGNAL, force_kill_grace_s))
    )
    signalled = False
    for termination_signal, grace_s in signals_and_bounds:
        try:
            os.killpg(process_group_id, termination_signal)
            signalled = True
        except ProcessLookupError:
            return signalled or not require_signal
        except PermissionError as error:
            if process_group_gone_after_permission_denied(process_group_id, owned_child):
                return signalled or not require_signal
            emit_warning(
                f"[spendguard] {warning_context}: signalling process group {process_group_id} "
                f"with {termination_signal} failed: {error}; a descendant may still be writing")
            return False
        except Exception as error:
            emit_warning(
                f"[spendguard] {warning_context}: signalling process group {process_group_id} "
                f"with {termination_signal} failed: {error}; a descendant may still be writing")
            return False
        deadline = time.monotonic() + grace_s
        while True:
            if owned_child is not None:
                owned_child.poll()
            try:
                os.killpg(process_group_id, PROCESS_GROUP_LIVENESS_PROBE_SIGNAL)
            except ProcessLookupError:
                return True
            except PermissionError as error:
                if process_group_gone_after_permission_denied(process_group_id, owned_child):
                    return True
                emit_warning(f"[spendguard] {warning_context}: checking process group {process_group_id} failed: "
                             f"{error}; a descendant may still be writing")
                break
            except Exception as error:
                emit_warning(
                    f"[spendguard] {warning_context}: checking process group {process_group_id} failed: "
                    f"{error}; a descendant may still be writing")
                break
            if sys.platform.startswith("linux") and process_group_has_only_zombies(process_group_id):
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(poll_interval_s, remaining))
    emit_warning(
        f"[spendguard] {warning_context}: process group {process_group_id} is still alive after the bounded "
        "SIGKILL wait; a descendant may still be writing")
    return False
