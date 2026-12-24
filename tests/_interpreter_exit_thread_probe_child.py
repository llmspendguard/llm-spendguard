"""Child probe: run the doctor startup-gate flow, then report threads alive at exit.

The probe hook drains every later-registered atexit hook first (atexit is LIFO and
the package's own hooks registered during interpreter startup), so the observation
matches the thread state the interpreter will actually finalize with. The doctor
test re-execs [sys.executable] + sys.argv for its isolation pass, so its source is
exec'd in-process rather than via runpy, keeping sys.argv[0] on this probe.
"""
import atexit
import sys
import threading

DOCTOR_STARTUP_GATE_TEST = "tests/test_doctor_startup_gate_verdict.py"
EXIT_THREAD_PROBE_SENTINEL = "EXIT-THREAD-PROBE-COMPLETE"

_exit_hooks_drained = False


def report_threads_alive_after_exit_hooks():
    global _exit_hooks_drained
    if _exit_hooks_drained:
        return
    _exit_hooks_drained = True
    atexit._run_exitfuncs()
    frames = sys._current_frames()
    for thread in threading.enumerate():
        if thread is threading.main_thread():
            continue
        frame = frames.get(thread.ident)
        location = f"{frame.f_code.co_filename}:{frame.f_lineno}" if frame is not None else "no-frame"
        print(f"ALIVE-THREAD name={thread.name!r} at={location}", file=sys.stderr, flush=True)
    print(EXIT_THREAD_PROBE_SENTINEL, file=sys.stderr, flush=True)


atexit.register(report_threads_alive_after_exit_hooks)

with open(DOCTOR_STARTUP_GATE_TEST) as doctor_test_source:
    exec(compile(doctor_test_source.read(), DOCTOR_STARTUP_GATE_TEST, "exec"),
         {"__name__": "__main__", "__file__": DOCTOR_STARTUP_GATE_TEST})
