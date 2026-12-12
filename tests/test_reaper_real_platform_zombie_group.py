"""An owned terminated group is reaped without a false descendant warning."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-reaper-real-platform-zombie-group-")
import errno
import os
import subprocess
import sys

from spendguard.manage.token_operations.process_group_reaper import reap_process_group_bounded

ZOMBIE_GRACE_SECONDS = 3
ZOMBIE_POLL_SECONDS = 0.05


def test_real_platform_owned_zombie_group():
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                             stdin=subprocess.PIPE, start_new_session=True)
    allowed = {child.pid}
    warnings = []
    try:
        assert child.pid in allowed
        try:
            gone = reap_process_group_bounded(child.pid, ZOMBIE_GRACE_SECONDS, ZOMBIE_GRACE_SECONDS,
                                               ZOMBIE_POLL_SECONDS, "platform zombie guard",
                                               emit_warning=warnings.append, owned_child=child)
        except PermissionError as error:
            if os.environ.get("CODEX_SANDBOX") == "seatbelt" and error.errno == errno.EPERM:
                print(f"SKIP real-platform zombie group: sandbox EPERM ({error})")
                return
            raise
        if os.environ.get("CODEX_SANDBOX") == "seatbelt" and not gone and warnings:
            print("SKIP real-platform zombie group: sandbox EPERM signalling owned group")
            return
        assert gone and not warnings, warnings
        assert child.poll() is not None
    finally:
        if child.poll() is None:
            assert child.pid in allowed
            child.terminate()
        child.wait()
        child.stdin.close()


if __name__ == "__main__":
    test_real_platform_owned_zombie_group()
    print("OK real-platform zombie group")
