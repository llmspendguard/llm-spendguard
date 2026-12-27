"""Cross-process lane admission: two SEPARATE processes on one subscription lane are co-governed by flock
slot-files, so lane calls across processes queue instead of all hitting the one plan at once.

The in-process semaphores cannot see another interpreter — but two `spendguard ask` runs, or a panel plus a
honestreview run, still share ONE Max / Codex / GLM plan per lane. This pins the file-lock layer that closes
that gap: a helper subprocess holds the single slot of a 1-slot lane; this process must then TIME OUT trying to
take the same slot, and SUCCEED once the helper releases (proving the OS frees the flock — no stale lock).

Offline, isolated home. Skips cleanly where fcntl is unavailable (non-POSIX), because the guarantee is too.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-dispatch-cross-process-lane-bound-")
import os
import select
import sys
import tempfile
import subprocess
import textwrap
from unittest import mock
from _runner_budget_calibration import scaled_test_hang_guard_seconds

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-xp-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

from spendguard import dispatch   # noqa: E402

fails = 0


def ck(label, cond, extra=""):
    global fails
    if not cond:
        fails += 1
    print(f"  [{'OK' if cond else 'FAIL'}] {label}{('  — ' + extra) if extra and not cond else ''}")


if dispatch._xp_off():
    print("  [SKIP] fcntl unavailable / XP off — cross-process gating not supported here (in-process bound still holds)")
    print("\nOK test_dispatch_cross_process_lane_bound: 0 failure(s)")
    sys.exit(0)

KEY = "lane:testplan"
HELPER_HELD_SIGNAL = "held"
HELPER_RELEASED_SIGNAL = "released"
HOME = os.environ["SPENDGUARD_HOME"]
held_flag = os.path.join(HOME, "helper_held")

# A helper PROCESS that grabs the single slot, signals HELD, waits for stdin, then frees it. Sharing
# SPENDGUARD_HOME means it shares the slot dir, so its flock and ours coordinate across the process boundary.
helper_src = textwrap.dedent(f"""
    import os, sys
    from spendguard import dispatch
    slot = dispatch._acquire_xp({KEY!r}, 1, {scaled_test_hang_guard_seconds()!r})
    open({held_flag!r}, 'w').close()
    print({HELPER_HELD_SIGNAL!r}, flush=True)
    sys.stdin.readline()
    slot.release()
    print({HELPER_RELEASED_SIGNAL!r}, flush=True)
""")

proc = subprocess.Popen([sys.executable, "-c", helper_src], env=dict(os.environ),
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
ready, _, _ = select.select([proc.stdout], [], [], scaled_test_hang_guard_seconds())
ck("helper subprocess acquired the single cross-process slot",
   bool(ready) and proc.stdout.readline().strip() == HELPER_HELD_SIGNAL and os.path.exists(held_flag))

timed_out = False
try:
    dispatch._acquire_xp(KEY, 1, 0.6)                 # the one slot is held by the OTHER process
except dispatch.DispatchTimeout:
    timed_out = True
ck("a second PROCESS cannot take the held lane slot — it times out (co-governed across processes)", timed_out)

proc.stdin.write("\n")
proc.stdin.flush()
ready, _, _ = select.select([proc.stdout], [], [], scaled_test_hang_guard_seconds())
ck("helper signalled slot release", bool(ready) and proc.stdout.readline().strip() == HELPER_RELEASED_SIGNAL)
proc.wait(timeout=scaled_test_hang_guard_seconds())
acquired, got = False, None
try:
    got = dispatch._acquire_xp(KEY, 1, 3)            # helper released → slot must be free (no stale lock)
    acquired = True
finally:
    if got is not None:
        got.release()
ck("once the other process releases, the slot is free again (the OS drops the flock — no stale lock)", acquired)

# A cancellation during flock must close the newly opened descriptor, even though
# it is a BaseException rather than an ordinary Exception.
opened = []
real_open = os.open
def record_slot_open(*args, **kwargs):
    fd = real_open(*args, **kwargs)
    opened.append(fd)
    return fd

with mock.patch.object(dispatch.os, "open", side_effect=record_slot_open), \
        mock.patch.object(dispatch._fcntl, "flock", side_effect=KeyboardInterrupt):
    try:
        dispatch._acquire_xp(KEY, 1, 1)
    except KeyboardInterrupt:
        pass
try:
    os.fstat(opened[-1])
    closed_after_cancel = False
except OSError:
    closed_after_cancel = True
ck("cancellation while acquiring a slot closes its descriptor", closed_after_cancel)

print(f"\n{'[FAIL]' if fails else 'OK'} test_dispatch_cross_process_lane_bound: {fails} failure(s)")
sys.exit(1 if fails else 0)
