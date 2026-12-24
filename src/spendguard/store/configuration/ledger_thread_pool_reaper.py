"""Release thread-owned ledger pools after their workers terminate."""

import sys
import threading

LEDGER_THREAD_REAP_INTERVAL_S = 0.1


class LedgerThreadPoolReaper:
    """Own worker pools until their threads finish, independently of garbage collection."""

    # Class-level default so the stop flag reads safe however the object was
    # constructed (a test may build a reaper with __new__ and never run __init__);
    # __init__ replaces it with per-instance state.
    stopping = False

    def __init__(self, condition):
        self.condition = condition
        self.pools = {}
        self.thread = None
        self.stopping = False

    def reap_ended_ledger_threads(self):
        """Close abandoned worker pools and stop when none remain."""
        while not self.stopping:
            with self.condition:
                ended = [owner for owner in self.pools if not owner.is_alive()]
                for owner in ended:
                    connections = self.pools.pop(owner)
                    for connection, _path in connections.values():
                        try:
                            connection.close()
                        except Exception as error:
                            print(f"Ledger thread connection close failed: {error}", file=sys.stderr)
                    self.condition.notify_all()
                if not self.pools:
                    self.thread = None
                    return
                self.condition.wait(LEDGER_THREAD_REAP_INTERVAL_S)

    def stop_ledger_thread_pool_reaper(self, deadline=None):
        """Wake the reaper and bound its possible connection-close work."""
        with self.condition:
            self.stopping = True
            thread = self.thread
            self.condition.notify_all()
        from spendguard.store.configuration import join_package_exit_thread
        join_package_exit_thread(thread, deadline)
        with self.condition:
            self.thread = None

    def register_ledger_thread_pool(self, connections):
        """Register a worker's pool for cleanup at thread exit."""
        owner = threading.current_thread()
        if owner is threading.main_thread():
            return
        with self.condition:
            if self.stopping:
                # After the interpreter-exit stop, a late worker must not restart
                # a reaper that can no longer be joined before finalization.
                return
            self.pools[owner] = connections
            if self.thread is None:
                self.thread = threading.Thread(target=self.reap_ended_ledger_threads,
                                               name="spendguard-ledger-pool-reaper", daemon=True)
                from spendguard.store.configuration import (
                    EXIT_PHASE_LEDGER_WORKERS, register_configured_package_exit_stop,
                )
                if not register_configured_package_exit_stop("ledger_thread_pool_reaper", EXIT_PHASE_LEDGER_WORKERS,
                                                             self.stop_ledger_thread_pool_reaper):
                    self.thread = None
                    self.stopping = True
                    return
                self.thread.start()
            self.condition.notify_all()
