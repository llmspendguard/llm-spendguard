"""Finalizer releases never wait for admission or accounting locks."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-ledger-finalizer-lock-separation-")
import gc
import threading
from pathlib import Path
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard.store.configuration import ledger_connection as managed
from spendguard.store.configuration import ledger_transient_connection as transient

TEST_DATABASE_NAME = "finalizer-lock.sqlite"


def exercise_transient_finalizer_under_locks():
    path = Path(managed.db_path()).parent / TEST_DATABASE_NAME
    admission = managed._LEDGER_ADMISSION.lock
    accounting = transient._RAW_LEDGER_COUNT_LOCK
    assert admission is not accounting, "admission and accounting locks must be distinct"
    with admission:
        connection = transient.open_transient_raw_ledger_connection(path)
        del connection
        gc.collect()
        assert transient.count_transient_raw_ledger_connections(path) == 0

    for held_lock in (admission, accounting):
        connection = transient.open_transient_raw_ledger_connection(path, check_same_thread=False)
        started = threading.Event()
        finished = threading.Event()
        def finalize_on_worker(started_event=started, finished_event=finished):
            nonlocal connection
            started_event.set()
            del connection
            gc.collect()
            finished_event.set()
        with held_lock:
            worker = threading.Thread(target=finalize_on_worker, daemon=True)
            worker.start()
            assert started.wait(scaled_test_hang_guard_seconds())
            assert finished.wait(scaled_test_hang_guard_seconds()), "finalizer waited for a held lock"
        worker.join(scaled_test_hang_guard_seconds())
        assert not worker.is_alive()
        assert transient.count_transient_raw_ledger_connections(path) == 0
    print("[OK] finalizers defer without blocking and counts drain")


if __name__ == "__main__":
    exercise_transient_finalizer_under_locks()
