"""No-request-scope ledger WRITER-LOCK admission still bounds its wait.

MCP dispatch enters a ledger request scope, but the fire-and-forget writer path
(a gated LLM call recording its spend) runs with no scope. On that path the
admission funnel ``effective_ledger_admission_deadline`` returns ``None`` BY
DESIGN: ``open_ledger_connection`` reads ``deadline_at is None`` as the signal to
join connection reclamation (``gc.collect``) before refusing a full ceiling,
rather than bypass it (see test_ledger_admission_reclamation_join). So the bound
belongs at the acquiring call site, not in the funnel. ``deadline_ledger_writer_lock``
is the writer-side site where ``None`` has no second meaning, so it falls back to
the durability budget and takes a bounded acquire. These guards assert BOTH: the
funnel stays ``None`` with no scope (a regression guard for the reclamation path),
and the writer lock fails fast under contention instead of waiting forever.
"""
import datetime
import fcntl
import os
import pathlib
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)
from _runner_budget_calibration import scaled_test_hang_guard_seconds  # noqa: E402

from spendguard import config
from spendguard.ledger import SpendLedger
from spendguard.manage.admission import budget
from spendguard.store.money_ledger import ledger_deadletter, ledger_writer
from spendguard.store.spend_search import ledger_read

NO_SCOPE_ADMISSION_PROBE_BUDGET_S = 0.05
NO_SCOPE_LEASE_CONTENTION_BUDGET_S = 0.02
NO_SCOPE_LEASE_EVENT_USD = "1.125000001"


class NoScopeLedgerAdmissionBoundGuards(unittest.TestCase):
    def test_no_scope_funnel_stays_none_to_preserve_connection_reclamation(self):
        # The test method runs outside any ledger request scope.
        self.assertIsNone(ledger_read.current_ledger_request_scope())
        # The no-scope, no-deadline funnel result MUST stay None: open_ledger_connection
        # keys `deadline_at is None` as "join gc.collect reclamation", not "bypass it".
        # Bounding this to a finite deadline flips that branch and wedges the reclamation
        # join (test_ledger_admission_reclamation_join). The bound lives at the acquire site.
        self.assertIsNone(ledger_read.effective_ledger_admission_deadline(None))
        # A caller-supplied explicit deadline is still honored unchanged with no scope.
        explicit = time.monotonic() + 123.0
        self.assertEqual(ledger_read.effective_ledger_admission_deadline(explicit), explicit)

    def test_no_scope_writer_lock_admission_fails_fast_instead_of_blocking(self):
        held_admission_lock = threading.Lock()
        self.assertTrue(held_admission_lock.acquire())  # never released: any unbounded acquire blocks forever
        self.addCleanup(held_admission_lock.release)
        probe_outcome = {}
        refusal_recorded = threading.Event()

        def attempt_contended_no_scope_admission():
            # A fresh thread carries no contextvars, so no ledger request scope is active.
            try:
                with patch.object(config, "LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S",
                                  NO_SCOPE_ADMISSION_PROBE_BUDGET_S):
                    with ledger_writer.deadline_ledger_writer_lock(held_admission_lock):
                        probe_outcome["result"] = "acquired"  # impossible: the lock is held
            except BaseException as admission_error:  # noqa: BLE001 - record any outcome for the assertion
                probe_outcome["result"] = type(admission_error).__name__
            finally:
                refusal_recorded.set()

        worker = threading.Thread(target=attempt_contended_no_scope_admission)
        worker.start()
        self.assertTrue(refusal_recorded.wait(scaled_test_hang_guard_seconds()))
        worker.join(timeout=scaled_test_hang_guard_seconds())
        self.assertFalse(worker.is_alive(),
                         "no-scope writer-lock admission waited unbounded on a held lock")
        self.assertEqual(probe_outcome.get("result"), "LedgerQueryDeadline")


class NoScopeLedgerWriteLeaseIntegrationGuard(unittest.TestCase):
    """The real write-lease path, with no ambient scope, under cross-process contention.

    ``cross_process_write_lease`` reads ``scope.deadline_at`` while polling for the OS
    lease (ledger_writer.py poll loop). With no ambient request scope, the only scope is
    the one the lease establishes for itself via ``ledger_serialized_write_scope``. This
    drives a genuine spend-deadletter drain (a no-scope writer path) against a held flock
    and asserts it FAST-FAILS with ``LedgerQueryDeadline`` -- never an ``AttributeError``
    from a None scope, and never an unbounded wait -- while preserving the retry evidence.
    """
    def setUp(self):
        self.lease_home = tempfile.TemporaryDirectory(dir=config.HOME)
        self.addCleanup(self.lease_home.cleanup)
        self.lease_path = pathlib.Path(self.lease_home.name) / pathlib.Path(__file__).stem
        self.lease_db_path_patch = patch.object(config, "db_path", return_value=self.lease_path)
        self.lease_db_path_patch.start()
        self.addCleanup(self.lease_db_path_patch.stop)
        self.addCleanup(ledger_writer.close_ledger_writers)
        self.lease_connection = sqlite3.connect(self.lease_path, check_same_thread=False)
        self.addCleanup(self.lease_connection.close)
        self.lease_ledger = SpendLedger(self.lease_path, owned_connection=self.lease_connection)
        self.lease_budget_patch = patch.object(budget._LEDGER_TL, "led", self.lease_ledger, create=True)
        self.lease_budget_patch.start()
        self.addCleanup(self.lease_budget_patch.stop)
        self.lease_spool = self.lease_path.with_suffix(".jsonl")
        self.lease_today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        self.lease_event = {"kind": "realtime", "usd": NO_SCOPE_LEASE_EVENT_USD,
                            "source": __name__, "day": self.lease_today, "dedup_key": __name__}

    def test_no_scope_write_lease_under_contention_fast_fails_without_none_deref(self):
        # Outside any ledger request scope, prime the owner with an uncontended no-scope write.
        self.assertIsNone(ledger_read.current_ledger_request_scope())
        ledger_deadletter.append_spend_deadletter_event(self.lease_spool, {"event": self.lease_event})
        retry_evidence = self.lease_spool.read_bytes()
        ledger_writer.run_ledger_write(lambda: None, self.lease_path)
        lock_path = pathlib.Path(str(self.lease_path) + ledger_writer.LEDGER_WRITER_LOCK_SUFFIX)
        # A released lease must not leave its former owner as a diagnostic holder.
        self.assertIsNone(ledger_writer.read_ledger_writer_lock_holder(lock_path))
        with lock_path.open("a") as cross_process_lease_blocker:
            fcntl.flock(cross_process_lease_blocker.fileno(), fcntl.LOCK_EX)  # hold the OS lease
            try:
                # Still no ambient scope: the lease's own write scope must bound the poll, and its
                # tiny durability budget must make it fast-fail rather than deref None or wait forever.
                self.assertIsNone(ledger_read.current_ledger_request_scope())
                with patch.object(config, "LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S",
                                  NO_SCOPE_LEASE_CONTENTION_BUDGET_S):
                    with self.assertRaises(ledger_read.LedgerQueryDeadline):
                        ledger_deadletter.drain_spend_deadletter_events((self.lease_spool,))
            finally:
                fcntl.flock(cross_process_lease_blocker.fileno(), fcntl.LOCK_UN)
        # Fast-fail left the evidence intact for a later retry; nothing was dropped.
        self.assertEqual(self.lease_spool.read_bytes(), retry_evidence)

    def test_no_scope_write_lease_contention_error_names_the_holder(self):
        # A persistent cross-process holder (simulated: hold the flock AND stamp as a real lease does)
        # must be NAMED in the timeout, so a wedged fleet/pytest run can see who held the ledger.
        self.assertIsNone(ledger_read.current_ledger_request_scope())
        ledger_deadletter.append_spend_deadletter_event(self.lease_spool, {"event": self.lease_event})
        ledger_writer.run_ledger_write(lambda: None, self.lease_path)
        lock_path = pathlib.Path(str(self.lease_path) + ledger_writer.LEDGER_WRITER_LOCK_SUFFIX)
        holder_label = f"pid {os.getpid()} holding for the contention-naming guard"
        with lock_path.open("a") as cross_process_lease_blocker:
            fcntl.flock(cross_process_lease_blocker.fileno(), fcntl.LOCK_EX)
            ledger_writer._ledger_writer_lock_holder_path(lock_path).write_text(holder_label)
            try:
                with patch.object(config, "LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S",
                                  NO_SCOPE_LEASE_CONTENTION_BUDGET_S):
                    with self.assertRaises(ledger_read.LedgerQueryDeadline) as caught_deadline:
                        ledger_deadletter.drain_spend_deadletter_events((self.lease_spool,))
            finally:
                fcntl.flock(cross_process_lease_blocker.fileno(), fcntl.LOCK_UN)
        contention_notes = getattr(caught_deadline.exception, "__notes__", [])
        self.assertTrue(any(holder_label in note for note in contention_notes),
                        f"contention deadline did not name the lock holder; notes={contention_notes}")

    def test_writer_lock_holder_stamp_roundtrips(self):
        stamp_lock_path = self.lease_path.with_suffix(".roundtrip.lock")
        self.assertIsNone(ledger_writer.read_ledger_writer_lock_holder(stamp_lock_path))
        ledger_writer.stamp_ledger_writer_lock_holder(stamp_lock_path)
        self.assertIn(f"pid {os.getpid()}",
                      ledger_writer.read_ledger_writer_lock_holder(stamp_lock_path) or "")

    def test_writer_lease_clears_holder_when_scope_raises(self):
        owner = ledger_writer._LedgerWriteOwner(str(self.lease_path))
        lock_path = pathlib.Path(str(self.lease_path) + ledger_writer.LEDGER_WRITER_LOCK_SUFFIX)
        with self.assertRaisesRegex(RuntimeError, "lease probe"):
            with owner.cross_process_write_lease():
                self.assertIn(f"pid {os.getpid()}",
                              ledger_writer.read_ledger_writer_lock_holder(lock_path) or "")
                raise RuntimeError("lease probe")
        self.assertIsNone(ledger_writer.read_ledger_writer_lock_holder(lock_path))


if __name__ == "__main__":
    unittest.main()
