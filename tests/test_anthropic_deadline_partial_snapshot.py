"""An interrupted Anthropic stream records provider usage already received."""
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-anthropic-deadline-snapshot-")

from spendguard import adapters, calls, config, gate, vendor_call

TASK_DEADLINE_S = 0.15
READ_BOUND_S = TASK_DEADLINE_S
WAIT_SLACK_S = 2.0
INPUT_TOKENS = 11
OUTPUT_TOKENS = 4
STREAM_FRAGMENT_INTERVAL_S = READ_BOUND_S / OUTPUT_TOKENS
MODEL_ID = "anthropic:claude-opus-4-8"


def test_anthropic_deadline_records_partial_snapshot_after_worker_exit():
    closed = threading.Event()
    exited = threading.Event()
    fragment_received = threading.Event()
    fragments = []
    snapshot = SimpleNamespace(usage=SimpleNamespace(input_tokens=INPUT_TOKENS, output_tokens=OUTPUT_TOKENS))

    class DeadlineSnapshotStream:
        current_message_snapshot = snapshot

        def get_final_message(self):
            # A live stream can continue producing fragments indefinitely; closure ends the next read.
            while True:
                fragments.append(OUTPUT_TOKENS)
                self.current_message_snapshot = snapshot
                fragment_received.set()
                if closed.wait(STREAM_FRAGMENT_INTERVAL_S):
                    break
            raise OSError("closed read")

    class DeadlineSnapshotManager:
        def __enter__(self):
            return DeadlineSnapshotStream()

        def __exit__(self, *args):
            exited.set()
            return False

    class DeadlineSnapshotClient:
        def __init__(self, **kwargs):
            self.messages = SimpleNamespace(stream=self.stream)

        def stream(self, **kwargs):
            return gate._GatedStreamManager(DeadlineSnapshotManager(), kwargs["model"], kwargs,
                                             time.monotonic(), "get_final_message",
                                             gate._est_anth_msg, gate._act_anth_msg)

        def close(self):
            closed.set()

    join_timeouts = []
    original_join = threading.Thread.join

    def record_deadline_snapshot_join(worker, timeout=None):
        join_timeouts.append(timeout)
        assert fragment_received.wait(WAIT_SLACK_S), "stream did not start before deadline join"
        return original_join(worker, timeout)

    connection = calls._calls_db()
    previous_id = connection.execute("SELECT COALESCE(MAX(id), 0) FROM calls").fetchone()[0]
    with patch("anthropic.Anthropic", DeadlineSnapshotClient), patch.object(config, "api_key", return_value="test"), \
            patch.object(vendor_call, "served_check", return_value="unchecked"), \
            patch.object(threading.Thread, "join", record_deadline_snapshot_join):
        result = adapters._call_once(MODEL_ID, "hi", max_tokens=100, timeout_s=TASK_DEADLINE_S)
        assert result.get("error_type") == "_CallDeadline"
        assert exited.wait(READ_BOUND_S + WAIT_SLACK_S), "worker did not exit after client close"
        assert fragments, "the stream did not deliver any fragments before closure"
        assert join_timeouts == [TASK_DEADLINE_S]
        rows = connection.execute(
            "SELECT in_tok,out_tok,cost,settlement_complete,token_usage_complete FROM calls WHERE model=? AND id>?",
            (MODEL_ID.split(":", 1)[1], previous_id),
        ).fetchall()
        assert rows == [(INPUT_TOKENS, OUTPUT_TOKENS, None, 0, 0)]


def test_anthropic_interrupted_stream_never_restarts_read_and_warns_on_record_failure():
    calls_to_getter = []

    class InterruptedStreamManager:
        __stream__ = SimpleNamespace(get_final_message=lambda: calls_to_getter.append(True))

        def __init__(self, snapshot):
            self.snapshot = snapshot

        def __enter__(self):
            return SimpleNamespace(current_message_snapshot=self.snapshot)

        def __exit__(self, *args):
            return False

    for snapshot in (None, SimpleNamespace(usage=SimpleNamespace(input_tokens=INPUT_TOKENS,
                                                               output_tokens=OUTPUT_TOKENS))):
        manager = gate._GatedStreamManager(InterruptedStreamManager(snapshot), MODEL_ID, {}, time.monotonic(),
                                           "get_final_message", gate._est_anth_msg, gate._act_anth_msg)
        with patch.object(gate, "_record_rt", side_effect=RuntimeError("record failed")), \
                patch.object(gate.sys.stderr, "write") as warnings:
            try:
                with manager:
                    raise OSError("read failed")
            except OSError as error:
                assert str(error) == "read failed"
            assert bool(warnings.call_count) == (snapshot is not None)
        assert calls_to_getter == []


if __name__ == "__main__":
    test_anthropic_deadline_records_partial_snapshot_after_worker_exit()
    test_anthropic_interrupted_stream_never_restarts_read_and_warns_on_record_failure()
    print("Anthropic deadline partial snapshot guard passed")
