"""Script proof that isolated and direct tests cannot read or mutate account store files."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

FILE_CONTAINMENT_STORE_NAME = ".spendguard"
FILE_CONTAINMENT_DOCUMENT_NAME = "protected.txt"
FILE_CONTAINMENT_LINK_NAME = "alias.txt"
FILE_CONTAINMENT_REFUSED = "REFUSED"
FILE_CONTAINMENT_ALLOWED = "ALLOWED"
FILE_CONTAINMENT_HOST_SLOT_COUNT = 1
FILE_CONTAINMENT_FIRST_SLOT_INDEX = 0
FILE_CONTAINMENT_LINKED_SLOT_INDEX = 1
FILE_CONTAINMENT_NO_HOOK_CHILD = """
import os, pathlib, pwd, site, sys
from types import SimpleNamespace
pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
registered = []
original_addaudithook = sys.addaudithook
def record_registration(callback):
    registered.append(callback.__name__)
    original_addaudithook(callback)
sys.addaudithook = record_registration
site.main()
from spendguard.store.configuration import isolated_sqlite_audit
sys.argv[0] = sys.argv[2]
assert 'isolated_store_path_audit_hook' not in registered, registered
pathlib.Path(sys.argv[3]).read_bytes()
print('ALLOWED')
"""
FILE_CONTAINMENT_CHILD = """
import fcntl, os, pathlib, pwd, site, sqlite3, sys
from types import SimpleNamespace
pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
sys.argv[0] = sys.argv[2]
sys.path.insert(0, str(pathlib.Path(sys.argv[2]).parents[1]))
operation = sys.argv[4]
target = pathlib.Path(sys.argv[3])
if operation == 'slot_probe':
    target.parent.mkdir(parents=True)
    fd = os.open(target, os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.environ['SPENDGUARD_TEST_INHERITED_SLOT'] = str(target)
    os.environ['SPENDGUARD_TEST_INHERITED_SLOT_FD'] = str(fd)
from spendguard.store.configuration import isolated_sqlite_audit
site.main()
try:
    if operation == 'read':
        target.read_bytes()
    elif operation == 'write':
        target.write_bytes(b'changed')
    elif operation == 'delete':
        target.unlink()
    elif operation == 'list':
        list(target.parent.iterdir())
    elif operation == 'sqlite':
        sqlite3.connect(target).close()
    elif operation == 'absolute_without_cwd':
        os.getcwd = lambda: (_ for _ in ()).throw(OSError('cwd unavailable'))
        target.read_bytes()
    elif operation in ('slot_probe', 'slot_create'):
        from scripts.test import chunked_suite
        with chunked_suite.host_test_subprocess_slot('containment proof') as (slot_fds, slot_name):
            assert slot_fds and pathlib.Path(slot_name) == target, (slot_fds, slot_name)
            assert chunked_suite.host_test_slot_is_locked(slot_name)
            assert list(target.parent.iterdir())
    else:
        raise AssertionError(operation)
except Exception as error:
    if operation in ('slot_probe', 'slot_create'):
        print(repr(error))
    print('REFUSED' if type(error).__name__ == 'IsolatedStorePathError' else type(error).__name__)
else:
    print('ALLOWED')
"""


def test_isolated_test_file_containment():
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        account = root / "account"
        store = account / FILE_CONTAINMENT_STORE_NAME
        store.mkdir(parents=True)
        protected = store / FILE_CONTAINMENT_DOCUMENT_NAME
        protected.write_bytes(b"original")
        link = root / FILE_CONTAINMENT_LINK_NAME
        link.symlink_to(protected)
        scratch_home = root / "home"
        scratch_home.mkdir()
        scratch_state = root / "state"
        scratch_state.mkdir()
        for isolated in (False, True):
            for operation, target in (("read", protected), ("write", protected),
                                      ("delete", protected), ("list", protected),
                                      ("sqlite", protected),
                                      ("read", link), ("write", link)):
                environment = dict(os.environ)
                environment["HOME"] = os.fspath(scratch_home)
                environment["SPENDGUARD_HOME"] = os.fspath(scratch_state)
                if isolated:
                    environment["SPENDGUARD_TEST_ISOLATED"] = "1"
                else:
                    environment.pop("SPENDGUARD_TEST_ISOLATED", None)
                child = subprocess.run(
                    [sys.executable, "-S", "-c", FILE_CONTAINMENT_CHILD,
                     os.fspath(account), os.fspath(Path(__file__).resolve()),
                     os.fspath(target), operation],
                    env=environment, capture_output=True, text=True, check=False)
                assert child.returncode == 0, child.stderr
                assert child.stdout.strip().splitlines()[-1] == FILE_CONTAINMENT_REFUSED, (
                    isolated, operation, child.stdout, child.stderr)
                assert protected.read_bytes() == b"original"


def test_direct_file_hook_allows_absolute_access_without_cwd():
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        account = root / "account"
        account.mkdir()
        target = root / FILE_CONTAINMENT_DOCUMENT_NAME
        target.write_bytes(b"safe")
        environment = dict(os.environ)
        environment["HOME"] = os.fspath(root / "home")
        environment["SPENDGUARD_HOME"] = os.fspath(root / "state")
        child = subprocess.run(
            [sys.executable, "-S", "-c", FILE_CONTAINMENT_CHILD,
             os.fspath(account), os.fspath(Path(__file__).resolve()),
             os.fspath(target), "absolute_without_cwd"],
            env=environment, capture_output=True, text=True, check=False)
        assert child.returncode == 0, child.stderr
        assert child.stdout.strip().splitlines()[-1] == FILE_CONTAINMENT_ALLOWED, child.stdout


def test_ordinary_process_installs_no_store_file_hook():
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        account = root / "account"
        store = account / FILE_CONTAINMENT_STORE_NAME
        store.mkdir(parents=True)
        protected = store / FILE_CONTAINMENT_DOCUMENT_NAME
        protected.write_bytes(b"original")
        environment = dict(os.environ)
        environment["HOME"] = os.fspath(root / "home")
        environment["SPENDGUARD_HOME"] = os.fspath(root / "state")
        environment.pop("SPENDGUARD_TEST_ISOLATED", None)
        child = subprocess.run(
            [sys.executable, "-S", "-c", FILE_CONTAINMENT_NO_HOOK_CHILD,
             os.fspath(account), os.fspath(Path(__file__).resolve()), os.fspath(protected)],
            env=environment, capture_output=True, text=True, check=False)
        assert child.returncode == 0, child.stderr
        assert child.stdout.strip().splitlines()[-1] == FILE_CONTAINMENT_ALLOWED, child.stdout


def test_account_store_host_slot_pool_is_narrowly_allowed():
    from scripts.test.chunked_suite import HOST_TEST_SLOTS_DIRECTORY, HOST_TEST_SLOT_FILE_TEMPLATE

    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        account = root / 'account'
        pool = account / FILE_CONTAINMENT_STORE_NAME / HOST_TEST_SLOTS_DIRECTORY
        slot = pool / HOST_TEST_SLOT_FILE_TEMPLATE.format(FILE_CONTAINMENT_FIRST_SLOT_INDEX)
        protected = account / FILE_CONTAINMENT_STORE_NAME / FILE_CONTAINMENT_DOCUMENT_NAME
        sibling = account / FILE_CONTAINMENT_STORE_NAME / (HOST_TEST_SLOTS_DIRECTORY + '-other')
        sibling.mkdir(parents=True)
        sibling_file = sibling / slot.name
        sibling_file.write_bytes(b'protected')
        environment = dict(os.environ)
        environment['HOME'] = os.fspath(root / 'home')
        environment['SPENDGUARD_HOME'] = os.fspath(root / 'state')
        environment['SPENDGUARD_TEST_HOST_SLOTS'] = str(FILE_CONTAINMENT_HOST_SLOT_COUNT)
        environment.pop('SPENDGUARD_TEST_HOST_SLOT_DIRECTORY', None)
        environment.pop('SPENDGUARD_TEST_INHERITED_SLOT', None)
        environment.pop('SPENDGUARD_TEST_INHERITED_SLOT_FD', None)

        def run_child(account_home, target, operation):
            child = subprocess.run(
                [sys.executable, '-S', '-c', FILE_CONTAINMENT_CHILD,
                 os.fspath(account_home), os.fspath(Path(__file__).resolve()),
                 os.fspath(target), operation],
                env=environment, capture_output=True, text=True, check=False)
            assert child.returncode == 0, child.stderr
            result = child.stdout.strip().splitlines()[-1]
            if operation in ('slot_probe', 'slot_create') and result != FILE_CONTAINMENT_ALLOWED:
                raise AssertionError((child.stdout, child.stderr))
            return result

        assert run_child(account, slot, 'slot_probe') == FILE_CONTAINMENT_ALLOWED
        pool_alias = root / 'pool-alias'
        pool_alias.symlink_to(pool, target_is_directory=True)
        assert run_child(account, pool_alias / slot.name, 'read') == FILE_CONTAINMENT_ALLOWED
        assert run_child(account, sibling_file, 'read') == FILE_CONTAINMENT_REFUSED
        protected.write_bytes(b'protected')
        linked_slot = pool / HOST_TEST_SLOT_FILE_TEMPLATE.format(FILE_CONTAINMENT_LINKED_SLOT_INDEX)
        linked_slot.symlink_to(protected)
        assert run_child(account, linked_slot, 'read') == FILE_CONTAINMENT_REFUSED
        ordinary_pool_file = pool / FILE_CONTAINMENT_DOCUMENT_NAME
        ordinary_pool_file.write_bytes(b'protected')
        assert run_child(account, ordinary_pool_file, 'read') == FILE_CONTAINMENT_REFUSED
        nested_pool_file = pool / 'nested' / slot.name
        nested_pool_file.parent.mkdir()
        nested_pool_file.write_bytes(b'protected')
        assert run_child(account, nested_pool_file, 'read') == FILE_CONTAINMENT_REFUSED
        new_account = root / 'new-account'
        new_slot = new_account / FILE_CONTAINMENT_STORE_NAME / HOST_TEST_SLOTS_DIRECTORY / slot.name
        creation_result = run_child(new_account, new_slot, 'slot_create')
        assert creation_result == FILE_CONTAINMENT_ALLOWED, creation_result
        assert new_slot.is_file()


if __name__ == "__main__":
    test_isolated_test_file_containment()
    test_direct_file_hook_allows_absolute_access_without_cwd()
    test_ordinary_process_installs_no_store_file_hook()
    test_account_store_host_slot_pool_is_narrowly_allowed()
