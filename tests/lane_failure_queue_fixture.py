"""Observe the real free-recovery hold with virtual time and recorded storage."""
import contextlib
import sys
import time
from unittest.mock import patch

from spendguard import lane_queue, lane_recovery
from spendguard.generate.work_integrity import work_integrity
from spendguard.store.money_ledger import ledger_writer
from spendguard.store.spend_search import ledger_read_accessors


QUEUE_OBSERVATION_ROW = lane_queue.QueueOwnedRowId(1, "fixture-worker", "fixture-lease")


class FailureQueueObservation:
    """Clock and durable-queue events for a single, sequential test case."""

    def __init__(self, write_error=None):
        self.write_error = write_error
        self.now = 0.0
        self.sleeps = []
        self.queue_events = []
        self.states = {}

    def __getattr__(self, name):
        return getattr(time, name)

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        if seconds <= 0:
            raise ValueError("virtual polling must advance time")
        self.sleeps.append(seconds)
        self.advance(seconds)

    def advance(self, seconds):
        if seconds < 0:
            raise ValueError("virtual time cannot move backwards")
        self.now += seconds

    def record_open(self, intent, task, *, sla_s):
        if self.write_error is not None:
            raise self.write_error
        self.queue_events.append(("open", intent, task, sla_s))
        self.states[QUEUE_OBSERVATION_ROW] = {"state": "leased"}
        return QUEUE_OBSERVATION_ROW

    def admit_owned_row(self, row, execution_s=None):
        state = self.states.get(row["id"])
        if not state or state["state"] != "leased":
            return False
        state["state"] = "admitted"
        return True

    def record_close(self, row_id, result):
        if self.write_error is not None:
            raise self.write_error
        self.queue_events.append(("close", row_id, dict(result)))
        self.states[row_id] = {"state": "failed" if result.get("error") else "done"}

    def row_results(self, row_ids):
        return {row_id: self.states[row_id] for row_id in row_ids if row_id in self.states}


@contextlib.contextmanager
def observe_failure_queue(write_error=None):
    """Inject virtual sleep/clock while retaining queue logic and partition proof.

    A nonpositive poll interval fails instead of spinning on a stationary clock.
    This fixture is sequential: the temporary time-module replacement is process-wide.
    """
    observation = FailureQueueObservation(write_error)
    real_hold = lane_queue.hold_free_recovery

    def virtual_hold(*args, **kwargs):
        # The queue imports time locally, so patch its import only during the hold.
        with patch.dict(sys.modules, {"time": observation}):
            return real_hold(*args, **kwargs)

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(lane_queue, "hold_free_recovery", virtual_hold))
        stack.enter_context(patch.object(lane_queue, "record_open", observation.record_open))
        stack.enter_context(patch.object(lane_queue, "record_close", observation.record_close))
        stack.enter_context(patch.object(lane_queue, "admit_queue_owned_row", observation.admit_owned_row))
        stack.enter_context(patch.object(lane_queue, "row_results", observation.row_results))
        stack.enter_context(patch.object(lane_recovery, "time", observation))
        stack.enter_context(patch.object(ledger_read_accessors, "resolve_ledger_request_scope",
                                         lambda **kwargs: contextlib.nullcontext()))
        stack.enter_context(patch.object(ledger_writer, "require_ledger_writer_request_live", lambda: None))
        stack.enter_context(patch.object(work_integrity, "emit_gate_event", lambda event: None))
        yield observation
