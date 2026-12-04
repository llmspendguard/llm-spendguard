"""Connection-bound provenance for ledger descriptors created during startup."""
import contextlib
import errno
import os
import threading
import time
import weakref
from pathlib import Path


LEDGER_DESCRIPTOR_FAMILY_SUFFIXES = ("", "-wal", "-shm")
_ledger_descriptor_owner_lock = threading.RLock()
_ledger_descriptor_owners = weakref.WeakKeyDictionary()
_ledger_descriptor_owner_pid = os.getpid()
_ledger_descriptor_capture_lock = threading.RLock()


def reset_inherited_ledger_descriptor_provenance():
    """A fork gets fresh locks and no authority over inherited connection fds."""
    global _ledger_descriptor_owner_lock, _ledger_descriptor_capture_lock
    global _ledger_descriptor_owners, _ledger_descriptor_owner_pid
    _ledger_descriptor_owner_lock = threading.RLock()
    _ledger_descriptor_capture_lock = threading.RLock()
    _ledger_descriptor_owners = weakref.WeakKeyDictionary()
    _ledger_descriptor_owner_pid = os.getpid()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=reset_inherited_ledger_descriptor_provenance)


def snapshot_ledger_family_descriptors(ledger_path):
    """Match DB-family inode identities against the process's numbered open fds."""
    resolved = Path(ledger_path).resolve()
    identities = set()
    for suffix in LEDGER_DESCRIPTOR_FAMILY_SUFFIXES:
        try:
            status = os.stat(str(resolved) + suffix)
        except FileNotFoundError:
            continue
        identities.add((status.st_dev, status.st_ino))
    found = set()
    for descriptor in os.listdir(Path(os.devnull).parent / "fd"):
        try:
            number = int(descriptor)
            status = os.fstat(number)
        except ValueError:
            continue
        except OSError as error:
            if error.errno != errno.EBADF:
                raise
            continue
        if (status.st_dev, status.st_ino) in identities:
            found.add(number)
    return found


def bind_created_ledger_descriptors(connection, ledger_path, before):
    """Bind only the descriptor difference created by this connection's setup."""
    created = snapshot_ledger_family_descriptors(ledger_path) - before
    with _ledger_descriptor_owner_lock:
        _ledger_descriptor_owners[connection] = (Path(ledger_path).resolve(), created)


def release_bound_ledger_descriptors(connection):
    """Forget ownership when its native connection closes."""
    with _ledger_descriptor_owner_lock:
        released = _ledger_descriptor_owners.pop(connection, None)
        if released is None:
            return
        ledger_path, owned = released
        # SQLite shares WAL/SHM and can defer closing an old DB handle until
        # the last sibling closes. Transfer only previously proven descriptors
        # that physically survived close, never adopt an unowned open handle.
        retained = owned & snapshot_ledger_family_descriptors(ledger_path)
        for sibling, (sibling_path, sibling_owned) in _ledger_descriptor_owners.items():
            if sibling_path == ledger_path:
                _ledger_descriptor_owners[sibling] = (sibling_path, sibling_owned | retained)
                break


def list_bound_ledger_descriptors(ledger_path):
    """Return only live connection provenance in this process generation."""
    if os.getpid() != _ledger_descriptor_owner_pid:
        return None
    resolved = Path(ledger_path).resolve()
    with _ledger_descriptor_owner_lock:
        return sorted({fd for path, owned in _ledger_descriptor_owners.values()
                       if path == resolved for fd in owned})


@contextlib.contextmanager
def serialize_ledger_descriptor_setup(deadline_at):
    """Keep managed connection opens from claiming each other's descriptor diff."""
    if deadline_at is None:
        admitted = _ledger_descriptor_capture_lock.acquire()
    else:
        admitted = _ledger_descriptor_capture_lock.acquire(timeout=max(0.0, deadline_at - time.monotonic()))
    if not admitted:
        raise TimeoutError("Ledger descriptor setup admission deadline exceeded")
    try:
        yield
    finally:
        _ledger_descriptor_capture_lock.release()


def try_acquire_ledger_descriptor_setup():
    """Attempt finalizer admission without ever blocking cyclic GC."""
    return _ledger_descriptor_capture_lock.acquire(blocking=False)


def release_ledger_descriptor_setup():
    """Release capture admission acquired by the finalizer."""
    _ledger_descriptor_capture_lock.release()


def count_bound_ledger_connections():
    """Count all currently tracked owners for admission-accounting checks."""
    with _ledger_descriptor_owner_lock:
        return len(_ledger_descriptor_owners)
