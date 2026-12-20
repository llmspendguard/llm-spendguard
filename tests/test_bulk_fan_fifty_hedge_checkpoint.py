"""Offline CLI proof: a stalled free arm must not strand a fifty-row fan."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-fifty-hedge-proof-")
import concurrent.futures
import contextlib
import io
import inspect
import json
import math
import threading
import types
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from spendguard import adapters, dispatch
from spendguard.manage.routing import lane_balance
from spendguard.platform import lanes

FIFTY_FAN_COUNT = 50
FIFTY_FAN_DEADLINE_SECONDS = 10
FIFTY_FAN_HEDGE_MILLISECONDS = 5
FIFTY_FAN_INTENT = "offline-fifty-hedge-proof"
FIFTY_FAN_ARMS = [("slow-proof-lane", "slow-proof-model"), ("fast-proof-lane", "fast-proof-model")]


def test_fifty_row_cli_hedges_and_preserves_finished_rows():
    """The free fallback runs while a slow primary is still in flight, with durable output."""
    release_slow = threading.Event()
    finished = set()
    finished_lock = threading.Condition()
    original_bulk = lane_balance.bulk_delegate
    assert {"clock", "futures"}.isdisjoint(inspect.signature(original_bulk).parameters)
    local_clock = threading.local()

    def fifty_proof_monotonic():
        return getattr(local_clock, "now", 0.0)

    def fifty_proof_wait(futures, timeout, return_when):
        # Advance the hedge clock at the scheduled deadline; worker completion is event-driven.
        done, pending = concurrent.futures.wait(futures, timeout=0, return_when=return_when)
        if done:
            return done, pending
        hedge_seconds = FIFTY_FAN_HEDGE_MILLISECONDS / 1000
        if timeout <= hedge_seconds or math.isclose(timeout, hedge_seconds):
            local_clock.now = fifty_proof_monotonic() + timeout
            return done, pending
        return concurrent.futures.wait(futures, return_when=return_when)

    def fifty_proof_adapter(model, prompt, **kwargs):
        assert kwargs["no_metered_fallback"]
        if model.startswith(FIFTY_FAN_ARMS[0][0]) and prompt != "row-0":
            release_slow.wait()
            return {"text": None, "error": "injected slow lane failure", "cost": 0}
        with finished_lock:
            finished.add(prompt)
            finished_lock.notify_all()
        return {"text": prompt, "cost": 0, "executor": model.split(":", 1)[0]}

    def fifty_proof_as_completed(futures, timeout):
        # The coordinator clock is frozen while workers run; completion wakes it, not wall time.
        assert timeout > 0
        return concurrent.futures.as_completed(futures)

    def fifty_proof_bulk(*args, **kwargs):
        return original_bulk(*args, max_workers=FIFTY_FAN_COUNT,
                             deadline_s=FIFTY_FAN_DEADLINE_SECONDS, **kwargs)

    runtime = (types.SimpleNamespace(monotonic=fifty_proof_monotonic), types.SimpleNamespace(
        ThreadPoolExecutor=concurrent.futures.ThreadPoolExecutor,
        FIRST_COMPLETED=concurrent.futures.FIRST_COMPLETED,
        TimeoutError=concurrent.futures.TimeoutError,
        wait=fifty_proof_wait, as_completed=fifty_proof_as_completed))

    with TemporaryDirectory(prefix="sg-fifty-fan-") as directory:
        root = Path(directory)
        input_path, output_path, checkpoint_path = root / "input", root / "output", root / "checkpoint"
        prompts = [f"row-{index}" for index in range(FIFTY_FAN_COUNT)]
        input_path.write_text("".join(json.dumps(prompt) + "\n" for prompt in prompts))
        signature = lane_balance.lane_bulk_work_signature(
            FIFTY_FAN_INTENT, None, None, None, True, None, effective_arms=FIFTY_FAN_ARMS,
            eval_model=lane_balance.resolve_lane_gate_judge(None)[0])
        arguments = ["--bulk", FIFTY_FAN_INTENT, "--jsonl", "--file", str(input_path),
                     "--out", str(output_path), "--checkpoint", str(checkpoint_path), "--refuse-billed",
                     "--gate-sig", signature, "--hedge-ms", str(FIFTY_FAN_HEDGE_MILLISECONDS)]
        stdout, stderr = io.StringIO(), io.StringIO()
        try:
            with (patch.object(lane_balance, "_bulk_arms", return_value=FIFTY_FAN_ARMS),
                  patch.object(lane_balance, "_fan_runtime_dependencies", return_value=runtime),
                  patch.object(lane_balance, "bulk_delegate", side_effect=fifty_proof_bulk),
                  patch.object(lane_balance._lane_gate_accessors, "resolve_mode", return_value="block"),
                  patch.object(lane_balance._lane_gate_accessors, "resolve_gate_status", return_value={"fresh": True}),
                  patch.object(adapters, "call", side_effect=fifty_proof_adapter),
                  patch.object(dispatch, "acquire_or_none", return_value=0),
                  patch.object(dispatch, "release"),
                  patch.object(dispatch, "lane_free", side_effect=lambda lane: FIFTY_FAN_COUNT if lane == FIFTY_FAN_ARMS[0][0] else FIFTY_FAN_COUNT - 1),
                  patch.object(lane_balance._reference_data_accessors, "resolve_lane_provider", side_effect=lambda lane: lane),
                  contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
                try:
                    code = lanes.main(arguments)
                    with finished_lock:
                        completed_before_return = set(finished)
                finally:
                    release_slow.set()
            if code:
                record = json.loads(stdout.getvalue())
                assert code == 26, (code, record, stderr.getvalue())
                result_path = Path(record["partial_results_path"])
            else:
                result_path = output_path
            rows = [json.loads(line) for line in result_path.read_text().splitlines()]
            assert {row["text"] for row in rows} == completed_before_return
            saved = [json.loads(line)["r"] for line in checkpoint_path.read_text().splitlines()]
            assert completed_before_return <= {row.get("text") for row in saved}
            assert code == 0 and completed_before_return == set(prompts), (code, len(completed_before_return), stderr.getvalue())
        finally:
            release_slow.set()


if __name__ == "__main__":
    test_fifty_row_cli_hedges_and_preserves_finished_rows()
    print("fifty-row CLI hedge proof: PASS")
