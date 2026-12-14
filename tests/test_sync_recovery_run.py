"""A sync's destructive steps share a fresh, restorable pre-run snapshot."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-sync-recovery-run-")
import os
import sqlite3
import tempfile
import contextlib

os.environ.setdefault("SPENDGUARD_HOME", tempfile.mkdtemp(prefix="sg-recovery-"))
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")

from spendguard import budget, config  # noqa: E402
from spendguard.manage.admission import admission_accessors  # noqa: E402


@contextlib.contextmanager
def test_ledger_recovery_scope():
    token = admission_accessors._recovery_run.set({})
    try:
        yield
    finally:
        admission_accessors._recovery_run.reset(token)


def verify_sync_recovery_steps(snapshot_step):
    """Require a snapshot before each step, sharing it only within this run."""
    with sqlite3.connect(config.db_path()) as db:
        db.execute("CREATE TABLE IF NOT EXISTS recovery_probe (value INTEGER)")
        db.execute("DELETE FROM recovery_probe")
        db.execute("INSERT INTO recovery_probe VALUES (0)")
    for old_snapshot in (config.HOME / "snapshots").glob("spend-*.db"):
        old_snapshot.unlink()
    before = set((config.HOME / "snapshots").glob("spend-*.db"))
    with test_ledger_recovery_scope():
        for step in range(3):
            snapshot_step(f"recovery-step-{step}")
            with sqlite3.connect(config.db_path()) as db:
                db.execute("UPDATE recovery_probe SET value = value + 1")
    created = set((config.HOME / "snapshots").glob("spend-*.db")) - before
    assert len(created) == 1, f"expected one new snapshot, got {len(created)}"
    with sqlite3.connect(next(iter(created))) as backup:
        assert backup.execute("SELECT value FROM recovery_probe").fetchone() == (0,)


# A mutant that skips the second step before any snapshot must fail the guard.
def skip_first_recovery_step(reason):
    if reason.endswith("0"):
        return
    budget.snapshot_once(reason)


try:
    verify_sync_recovery_steps(skip_first_recovery_step)
except AssertionError:
    print("OK mutation: missing first recovery point is detected")
else:
    raise AssertionError("missing recovery point mutant survived")

# Reproduce the former forced snapshot for each distinct reason.
def per_reason_recovery_snapshot(reason):
    return budget.snapshot(reason=reason, force=True)


try:
    verify_sync_recovery_steps(per_reason_recovery_snapshot)
except AssertionError:
    print("OK mutation: old per-reason snapshots are detected")
else:
    raise AssertionError("old per-reason behavior survived")

verify_sync_recovery_steps(budget.snapshot_once)
print("OK three steps share one pre-run snapshot and restore pre-run state")

# A failure must never poison deduplication: the next step must attempt a snapshot.
original_snapshot = budget.snapshot
attempts = []
def fail_recovery_snapshot(**kwargs):
    attempts.append(kwargs)
    return None
budget.snapshot = fail_recovery_snapshot
try:
    with test_ledger_recovery_scope():
        for reason in ("failed-first", "failed-second"):
            try:
                budget.snapshot_once(reason)
            except RuntimeError:
                pass
            else:
                raise AssertionError("snapshot failure did not stop mutation")
    assert len(attempts) == 2
finally:
    budget.snapshot = original_snapshot
print("OK failed snapshot does not mark run protected")

# The public sync entry point must create a new scope even in a long-lived process.
from spendguard.egress import saas  # noqa: E402
original_sync_body = saas._sync_with_recovery_scope
scopes = []
def capture_sync_recovery_scope(**kwargs):
    scopes.append(admission_accessors._recovery_run.get())
    return {}
saas._sync_with_recovery_scope = capture_sync_recovery_scope
try:
    saas.sync()
    saas.sync()
    assert all(scope is not None for scope in scopes)
    assert scopes[0] is not scopes[1]
    assert admission_accessors._recovery_run.get() is None
finally:
    saas._sync_with_recovery_scope = original_sync_body
print("OK sync creates and resets a distinct recovery scope per invocation")
