"""A run that says it is an isolated test may never open the account's own ledger.

The SQLite audit hook used to take its scratch roots from HOME and SPENDGUARD_HOME.
A run that set the isolation flag without a scratch home therefore named the real
home as scratch, and on 2026-12-14 a test rewrote the provider on 873,396 live rows.

Every case runs in a child whose password-database entry is a decoy account, so the
decoy ledger stands in for the live one and the operator's real home is never named.
"""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-isolated-run-refuses-account-ledger-")
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

ACCOUNT_LEDGER_SEED_PROVIDER = "anthropic"
ACCOUNT_LEDGER_OVERWRITE_PROVIDER = "(reconciled)"
ACCOUNT_LEDGER_REFUSED = "REFUSED"
ACCOUNT_LEDGER_OPENED = "OPENED"
ACCOUNT_LEDGER_STATE_DIRECTORY = ".spendguard"
ACCOUNT_LEDGER_FILENAME = "spend.db"
ACCOUNT_LEDGER_CHILD_TIMEOUT_S = 120

# The venv's own startup hooks import spendguard, and that import writes registry
# state. The child therefore starts with -S, puts the decoy account in place, and only
# then runs Python's normal startup, so those hooks run under the guard as well.
ACCOUNT_LEDGER_CHILD = """
import os, pwd, site, sys
from types import SimpleNamespace
pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=os.environ["DECOY_ACCOUNT_HOME"])
assert "spendguard" not in sys.modules
site.main()
import sqlite3
from spendguard import config
try:
    if sys.argv[1] == "ledger-opener":
        connection = config.open_ledger_connection(sys.argv[2])
    else:
        connection = sqlite3.connect(sys.argv[2], uri=sys.argv[2].startswith("file:"))
    if sys.argv[3] == "write":
        connection.execute("UPDATE spend_events SET provider='(reconciled)'")
        connection.commit()
    connection.close()
except config.IsolatedSQLitePathError as refusal:
    print("REFUSED", refusal)
else:
    print("OPENED")
"""


def seed_decoy_account_ledger(account_home):
    """Create the ledger that stands in for the operator's live one."""
    state_home = account_home / ACCOUNT_LEDGER_STATE_DIRECTORY
    state_home.mkdir(parents=True)
    ledger = state_home / ACCOUNT_LEDGER_FILENAME
    connection = sqlite3.connect(ledger)
    connection.execute("CREATE TABLE spend_events (provider TEXT)")
    connection.execute("INSERT INTO spend_events VALUES (?)", (ACCOUNT_LEDGER_SEED_PROVIDER,))
    connection.commit()
    connection.close()
    return ledger


def decoy_state_home_contents(ledger):
    """Read the whole folder: a write can sit in the WAL and leave spend.db unchanged."""
    return {entry.name: entry.read_bytes() for entry in ledger.parent.iterdir()}


def attempt_open(account_home, target, *, home, spendguard_home, flag="1", opener="sqlite", access="write"):
    """Open `target` in a child process that sees the decoy account."""
    environment = {
        **os.environ,
        "DECOY_ACCOUNT_HOME": str(account_home),
        "HOME": str(home),
        "SPENDGUARD_HOME": str(spendguard_home),
        "SPENDGUARD_TEST_ISOLATED": flag,
    }
    child = subprocess.run(
        [sys.executable, "-S", "-c", ACCOUNT_LEDGER_CHILD, opener, str(target), access],
        env=environment, capture_output=True, text=True, timeout=ACCOUNT_LEDGER_CHILD_TIMEOUT_S)
    assert child.returncode == 0, child.stderr
    return child.stdout.strip().splitlines()[-1]


def assert_refused_and_untouched(account_home, ledger, target, **attempt):
    before = decoy_state_home_contents(ledger)
    outcome = attempt_open(account_home, target, **attempt)
    assert outcome.startswith(ACCOUNT_LEDGER_REFUSED), (outcome, attempt)
    after = decoy_state_home_contents(ledger)
    changed = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))
    assert not changed, (changed, attempt)


def test_flag_without_a_scratch_home_cannot_reach_the_account_ledger():
    """The 2026-12-14 shape: the flag is set and both home variables name the real home."""
    with tempfile.TemporaryDirectory() as root:
        account_home = Path(root).resolve() / "account"
        ledger = seed_decoy_account_ledger(account_home)
        for opener in ("sqlite", "ledger-opener"):
            assert_refused_and_untouched(
                account_home, ledger, ledger, home=account_home, spendguard_home=ledger.parent, opener=opener)


def test_any_flag_value_the_tests_accept_is_guarded():
    """Test files skip their own temporary home for any non-empty flag, not only "1"."""
    with tempfile.TemporaryDirectory() as root:
        account_home = Path(root).resolve() / "account"
        ledger = seed_decoy_account_ledger(account_home)
        for flag in ("true", "yes", "0"):
            assert_refused_and_untouched(
                account_home, ledger, ledger, home=account_home, spendguard_home=ledger.parent, flag=flag)


def test_other_spellings_of_the_account_ledger_are_refused():
    """A link, a read-only URI, and a scratch root that contains the account home all still name it."""
    with tempfile.TemporaryDirectory() as root:
        base = Path(root).resolve()
        account_home = base / "account"
        ledger = seed_decoy_account_ledger(account_home)
        scratch = base / "scratch"
        scratch.mkdir()
        linked_state_home = scratch / "linked-state"
        linked_state_home.symlink_to(ledger.parent, target_is_directory=True)
        assert_refused_and_untouched(
            account_home, ledger, linked_state_home / ledger.name, home=scratch, spendguard_home=linked_state_home)
        assert_refused_and_untouched(
            account_home, ledger, f"{ledger.as_uri()}?mode=ro", home=account_home,
            spendguard_home=ledger.parent, access="read")
        assert_refused_and_untouched(account_home, ledger, ledger, home=base, spendguard_home=scratch)
        respelled = ledger.parent.with_name(ACCOUNT_LEDGER_STATE_DIRECTORY.upper()) / ledger.name
        if respelled.exists():  # only a case-insensitive filesystem opens the same file here
            assert_refused_and_untouched(
                account_home, ledger, respelled, home=account_home, spendguard_home=ledger.parent)


def test_scratch_homes_and_ordinary_runs_still_open():
    """The refusal is limited to test runs and to the account's own state folder."""
    with tempfile.TemporaryDirectory() as root:
        base = Path(root).resolve()
        account_home = base / "account"
        ledger = seed_decoy_account_ledger(account_home)
        scratch_ledger = seed_decoy_account_ledger(base / "scratch")
        assert attempt_open(
            account_home, scratch_ledger, home=base / "scratch",
            spendguard_home=scratch_ledger.parent) == ACCOUNT_LEDGER_OPENED
        assert attempt_open(
            account_home, ledger, home=account_home, spendguard_home=ledger.parent,
            flag="") == ACCOUNT_LEDGER_OPENED
        connection = sqlite3.connect(ledger)
        assert connection.execute("SELECT provider FROM spend_events").fetchall() == [
            (ACCOUNT_LEDGER_OVERWRITE_PROVIDER,)]
        connection.close()


if __name__ == "__main__":
    test_flag_without_a_scratch_home_cannot_reach_the_account_ledger()
    test_any_flag_value_the_tests_accept_is_guarded()
    test_other_spellings_of_the_account_ledger_are_refused()
    test_scratch_homes_and_ordinary_runs_still_open()
    print("[OK] an isolated run cannot open the account's own ledger")
