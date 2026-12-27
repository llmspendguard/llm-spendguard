"""Discover process-owned ledger locks and prove fork replaces every one."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)
import importlib
import multiprocessing
import os
import sys
import threading
import types

from _pytest_fixture_bridge import run_pytest_style
from _runner_budget_calibration import scaled_test_hang_guard_seconds


LEDGER_FORK_INVENTORY_MODULES = (
    "config", "ledger_writer", "ledger_deadletter", "ledger_read", "ledger_request_cursor",
    "ledger_wal_maintenance", "mcp_fd_lifecycle", "calls", "callio", "learn",
    "semcache", "bulkgate", "batch_tracker", "content_retention",
    # budget_ledger_access owns budget's _lock after the ledger-access carve. Inventory the
    # owner because the at-fork callback rebinds the leaf global, not budget's facade re-export.
    "manage.admission.budget_ledger_access",
    # config_store owns _scoped_intent_cap_lock after the configuration carve; the facade
    # ("config") no longer re-exports it (a re-import would go stale at fork), so inventory it
    # at its owning module where new_fork_reset_ledger_state actually rebinds it in the child.
    "store.configuration.config_store",
    # ledger_connection owns the pool locks + read-pool Condition after carve 2; the facade does
    # NOT re-export them (the at-fork callback rebinds the LEAF's globals, so a facade re-import
    # would go stale), so inventory them here where _abandon_inherited_ledger_generation_in_fork_child
    # actually replaces them in the child.
    "store.configuration.ledger_connection",
)
LEDGER_FORK_LOCK_TYPES = (type(threading.Lock()), type(threading.RLock()), threading.Condition)


def discover_ledger_process_locks():
    inventory = {}
    for module_name in LEDGER_FORK_INVENTORY_MODULES:
        module = importlib.import_module("spendguard." + module_name)
        for state_name, state in tuple(vars(module).items()):
            if isinstance(state, LEDGER_FORK_LOCK_TYPES):
                inventory[(module.__name__, state_name, None)] = state
            elif (not isinstance(state, (type, types.ModuleType))
                  and type(state).__module__ == module.__name__ and hasattr(state, "__dict__")):
                for attribute, value in tuple(vars(state).items()):
                    if isinstance(value, LEDGER_FORK_LOCK_TYPES):
                        inventory[(module.__name__, state_name, attribute)] = value
    return inventory


def verify_child_ledger_lock_inventory(inherited):
    fresh = discover_ledger_process_locks()
    assert fresh.keys() == inherited.keys()
    for location, lock in fresh.items():
        assert lock is not inherited[location], location
        assert lock.acquire(blocking=False), location
        lock.release()


def test_all_discovered_ledger_process_locks_reset_after_fork():
    if not hasattr(os, "fork"):
        return
    inventory = discover_ledger_process_locks()
    assert inventory
    held = threading.Event()
    release = threading.Event()
    owner_errors = []

    def hold_discovered_ledger_process_locks():
        acquired = []
        try:
            for lock in inventory.values():
                lock.acquire()
                acquired.append(lock)
            held.set()
            if not release.wait(scaled_test_hang_guard_seconds()):
                owner_errors.append("owner released before child completion")
        finally:
            for lock in reversed(acquired):
                lock.release()

    owner = threading.Thread(target=hold_discovered_ledger_process_locks, daemon=True)
    child = multiprocessing.get_context("fork").Process(
        target=verify_child_ledger_lock_inventory, args=(inventory,))
    owner.start()
    try:
        assert held.wait(scaled_test_hang_guard_seconds())
        child.start()
        child.join(scaled_test_hang_guard_seconds())
        assert not child.is_alive(), "fork lock inventory child blocked"
        assert child.exitcode == 0
    finally:
        if child.pid is not None and child.is_alive():
            child.kill()
            child.join(scaled_test_hang_guard_seconds())
        release.set()
        owner.join(scaled_test_hang_guard_seconds())
        assert not owner.is_alive()
        assert not owner_errors, owner_errors


if __name__ == "__main__":
    sys.exit(run_pytest_style(globals()))
