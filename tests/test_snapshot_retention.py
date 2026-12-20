"""Full backups are retained until the background owner verifies a newer copy."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-snapshot-retention-")
import os
import sys
import atexit
import shutil
import sqlite3
import tempfile

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-snapret-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
atexit.register(shutil.rmtree, os.environ["SPENDGUARD_HOME"], ignore_errors=True)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from spendguard import budget, config   # noqa: E402
from spendguard.platform import full_snapshot_retention   # noqa: E402

SNAPSHOT_OLD_ACCESS_TIME_NS = 1


def report_check(name, cond):
    """Print one PASS/FAIL line and return [] on pass or [name] on fail, so the caller accumulates failures."""
    print(("  [OK] " if cond else "  [FAIL] ") + name)
    return [] if cond else [name]


fails = []

# a minimal but valid ledger db at config.db_path() — snapshot() copies it via the sqlite backup API
_con = sqlite3.connect(config.db_path())
_con.execute("CREATE TABLE IF NOT EXISTS spend_events(x)")
_con.commit()
_con.close()
SNAP = config.HOME / "snapshots"


def _n_snaps():
    return len(list(SNAP.glob("spend-*.db")))


print("-- creation preserves all copies for verified background retention --")
for i in range(6):
    budget.snapshot(reason=f"ret-test-{i}", keep=None, force=True)
fails += report_check("creation does not prune unverified copies", _n_snaps() == 6)

_stale = SNAP / "spend-00000000T000000Z-stale.db"
_stale.write_text("x")
(SNAP / "spend-00000000T000000Z-stale.db-wal").write_text("x")
(SNAP / "spend-00000000T000000Z-stale.db-shm").write_text("x")
# A verification read may update an old access time without changing the backup.
_newest = max(SNAP.glob("spend-*.db"), key=lambda path: (path.name.split("-", 2)[1], path.stat().st_mtime_ns))
os.utime(_newest, ns=(SNAPSHOT_OLD_ACCESS_TIME_NS, _newest.stat().st_mtime_ns))
def _complete_snapshot_verification(state_path, _lease):
    full_snapshot_retention._execute_full_snapshot_attempt(state_path)


for _ in range(_n_snaps() + 1):
    if _n_snaps() <= 1:
        break
    budget.retain_verified_full_snapshots(SNAP, _start_verifier=_complete_snapshot_verification)
fails += report_check("verified retention keeps exactly one snapshot", _n_snaps() == 1)
fails += report_check("pruned WAL companion was removed", not (SNAP / (_stale.name + "-wal")).exists())
fails += report_check("pruned SHM companion was removed", not (SNAP / (_stale.name + "-shm")).exists())

print(f"\n{'[FAIL]' if fails else 'OK'} test_snapshot_retention: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
