"""Release thread-owned ledger pools after their workers terminate."""

import sys
import threading

LEDGER_THREAD_REAP_INTERVAL_S = 0.1


class LedgerThreadPoolReaper:
    """Own worker pools until their threads finish, independently of garbage collection."""

    def __init__(self, condition):
        self.condition = condition
        self.pools = {}
        self.thread = None

    def reap_ended_ledger_threads(self):
        """Close abandoned worker pools and stop when none remain."""
        while True:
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

    def register_ledger_thread_pool(self, connections):
        """Register a worker's pool for cleanup at thread exit."""
        owner = threading.current_thread()
        if owner is threading.main_thread():
            return
        with self.condition:
            self.pools[owner] = connections
            if self.thread is None:
                self.thread = threading.Thread(target=self.reap_ended_ledger_threads, daemon=True)
                self.thread.start()
            self.condition.notify_all()
