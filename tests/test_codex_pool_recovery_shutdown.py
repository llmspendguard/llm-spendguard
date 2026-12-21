"""Recovery threads must finish before pool and interpreter shutdown return."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-codex-recovery-shutdown-")
import atexit
import os
import subprocess
import sys
import threading

from spendguard import codex_daemon

RECOVERY_WAIT_S = 10
SHUTDOWN_OBSERVATION_S = 0.2
EXIT_RUNS = 20
FAILED_EXIT = 1


class _RecoveryShutdownWorker:
    def __init__(self):
        self.recovery_entered = threading.Event()
        self.shutdown_release = threading.Event()
        self.finish_recovery = threading.Event()
        self.shutdown_calls = 0

    def shutdown(self):
        self.shutdown_calls += 1
        if self.shutdown_calls > 1:
            self.shutdown_release.set()

    def ensure_running(self):
        self.recovery_entered.set()
        if not self.shutdown_release.wait(RECOVERY_WAIT_S):
            raise RuntimeError("pool shutdown did not release recovery")
        self.finish_recovery.wait(RECOVERY_WAIT_S)
        return None

    def running(self):
        return False


def _recovery_shutdown_fixture():
    worker = _RecoveryShutdownWorker()
    pool = codex_daemon._CodexDaemonPool(lambda: worker, size=1)
    pool._slots.acquire(0)
    pool._pool_start_recovery(worker)
    assert worker.recovery_entered.wait(RECOVERY_WAIT_S)
    with pool._pool_lock:
        recovery = next(iter(pool._pool_recoveries))
    return pool, worker, recovery


def test_shutdown_waits_for_blocked_recovery_to_exit():
    pool, worker, recovery = _recovery_shutdown_fixture()
    shutdown_finished = threading.Event()

    def shutdown_pool():
        pool.shutdown()
        shutdown_finished.set()

    shutdown_thread = threading.Thread(target=shutdown_pool)
    shutdown_thread.start()
    try:
        assert worker.shutdown_release.wait(RECOVERY_WAIT_S)
        assert not shutdown_finished.wait(SHUTDOWN_OBSERVATION_S), "shutdown returned with recovery still blocked"
    finally:
        worker.finish_recovery.set()
        shutdown_thread.join(RECOVERY_WAIT_S)
        recovery.join(RECOVERY_WAIT_S)
    assert not shutdown_thread.is_alive()
    assert not recovery.is_alive()


def _exit_with_recovering_pool():
    pool, worker, recovery = _recovery_shutdown_fixture()

    timer = threading.Timer(SHUTDOWN_OBSERVATION_S, worker.finish_recovery.set)

    def check_recovery_exited():
        if recovery.is_alive():
            os._exit(FAILED_EXIT)
        timer.join(RECOVERY_WAIT_S)

    def release_and_shutdown():
        timer.start()
        pool.shutdown()

    atexit.register(check_recovery_exited)
    atexit.register(release_and_shutdown)


def test_recovering_pool_exits_cleanly_repeatedly():
    results = [subprocess.run([sys.executable, __file__, "subprocess"], capture_output=True, text=True,
                              timeout=RECOVERY_WAIT_S * 3, check=False) for _ in range(EXIT_RUNS)]
    failures = [(result.returncode, result.stderr) for result in results
                if result.returncode != 0 or "Fatal Python error" in result.stderr]
    assert not failures, f"{len(failures)}/{EXIT_RUNS} subprocess exits failed"


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "subprocess":
        _exit_with_recovering_pool()
    else:
        test_shutdown_waits_for_blocked_recovery_to_exit()
        test_recovering_pool_exits_cleanly_repeatedly()
