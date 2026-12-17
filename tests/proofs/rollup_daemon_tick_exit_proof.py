"""Explicitly exercise the archived pre-fix tick; pass its src directory as argv[1]."""
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile


PROOF_EVENT_SOURCE = "daemon-tick-proof"
PROOF_CLOSED_DAY = "2000-01-01"
PROOF_EVENT_AMOUNT = "1"
PROOF_WAIT_SECONDS = 10
PROOF_AUDIT_THREAD_NAME = "spendguard-rollup-fingerprint-audit"
PROOF_AUDIT_CURSOR_TABLE = "rollup_audit_cursor"


def run_rollup_daemon_tick_child(database, release_worker):
    import threading
    from unittest.mock import patch
    from spendguard import config, ledger
    from spendguard.store.money_ledger import ledger_daily_rollup
    from spendguard.analyze import spend_reporting
    from spendguard.manage.token_operations import lane_queue

    writer = ledger.SpendLedger(database, owned_connection=config.open_ledger_connection(database))
    writer.record_event({"source": PROOF_EVENT_SOURCE, "day": PROOF_CLOSED_DAY, "realtime_usd": PROOF_EVENT_AMOUNT})
    entered = threading.Event()
    release = threading.Event()
    original_audit = ledger_daily_rollup.rollup_fingerprint_audit

    def blocked_audit(context):
        entered.set()
        release.wait()
        return original_audit(context)

    def schedule_receipt(**_kwargs):
        ledger_daily_rollup.schedule_rollup_fingerprint_audit(database)
        assert entered.wait(PROOF_WAIT_SECONDS), "daemon never started"
        return {}

    def run_receipt_only(name, operation):
        if name == "receipt_render_snapshot":
            operation()

    with patch.object(ledger_daily_rollup, "rollup_fingerprint_audit", side_effect=blocked_audit), \
            patch.object(spend_reporting, "refresh_receipt_render_snapshot", side_effect=schedule_receipt), \
            patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
            patch.object(lane_queue, "_release_drain_lock"), \
            patch.object(lane_queue, "read_background_maintenance_status", return_value={}), \
            patch.object(lane_queue, "maintain_ledger_space_report"), \
            patch.object(lane_queue, "run_recorded_background_maintenance", side_effect=run_receipt_only):
        assert not lane_queue.run_queue_background_maintenance()
        if release_worker:
            release.set()
            workers = [thread for thread in threading.enumerate()
                       if thread.name == PROOF_AUDIT_THREAD_NAME]
            for worker in workers:
                worker.join(PROOF_WAIT_SECONDS)
                assert not worker.is_alive(), "audit worker failed to finish"


def prove_rollup_daemon_tick_exit(archived_src):
    with tempfile.TemporaryDirectory() as scratch:
        root = pathlib.Path(scratch)
        for release_worker in (False, True):
            home = root / str(release_worker)
            home.mkdir()
            database = home / "ledger.sqlite"
            env = dict(os.environ, HOME=str(home), SPENDGUARD_HOME=str(home / "spendguard"),
                       PYTHONUSERBASE=str(home / "userbase"), PYTHONPATH=str(archived_src))
            subprocess.run([sys.executable, __file__, "--child", str(database), str(int(release_worker))],
                           env=env, check=True)
            with sqlite3.connect(database) as connection:
                persisted = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (PROOF_AUDIT_CURSOR_TABLE,)).fetchone() is not None
            assert persisted == release_worker, (release_worker, persisted)
            print(f"worker released={release_worker}: audit cursor persisted={persisted}")


if __name__ == "__main__":
    if sys.argv[1] == "--child":
        run_rollup_daemon_tick_child(pathlib.Path(sys.argv[2]), bool(int(sys.argv[3])))
    else:
        prove_rollup_daemon_tick_exit(pathlib.Path(sys.argv[1]).resolve())
