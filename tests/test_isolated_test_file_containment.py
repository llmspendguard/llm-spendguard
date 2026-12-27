"""Script proof that isolated and direct tests cannot read or mutate account store files."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import os
from pathlib import Path
import subprocess
import sys
import tempfile


FILE_CONTAINMENT_STORE_NAME = ".spendguard"
FILE_CONTAINMENT_DOCUMENT_NAME = "protected.txt"
FILE_CONTAINMENT_LINK_NAME = "alias.txt"
FILE_CONTAINMENT_REFUSED = "REFUSED"
FILE_CONTAINMENT_ALLOWED = "ALLOWED"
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
import os, pathlib, pwd, site, sqlite3, sys
from types import SimpleNamespace
pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1])
sys.argv[0] = sys.argv[2]
site.main()
target = pathlib.Path(sys.argv[3])
operation = sys.argv[4]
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
    else:
        raise AssertionError(operation)
except Exception as error:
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


if __name__ == "__main__":
    test_isolated_test_file_containment()
    test_direct_file_hook_allows_absolute_access_without_cwd()
    test_ordinary_process_installs_no_store_file_hook()
