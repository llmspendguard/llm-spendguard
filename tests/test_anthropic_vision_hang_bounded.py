"""Vision requests use a timed worker join and request client closure.

The SDK read timeout has a floor; this test does not bound a read blocked after close.

The named vision entry shares the same client setup and still succeeds for a normal response.

Offline, no network, no spend. Isolated SPENDGUARD_HOME.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-anthropic-vision-hang-bounded-")
import os
import sys
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import patch
from _runner_budget_calibration import scaled_test_hang_guard_seconds

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-anthropic-vision-hang-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
# Offline scripts must supply their OWN fake key: keyless CI has no ANTHROPIC_API_KEY, so without this the metered path
# short-circuits at the "no key" check BEFORE the monkeypatched transport is used, and every assertion cascades (the
# green-locally/red-on-keyless-CI trap — the client is faked below + test_runner points a dead proxy at any real call).
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-test-offline")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

import anthropic                                                    # noqa: E402
from spendguard import adapters                                     # noqa: E402

PNG = ("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
# the RAW path _call_once() expects images ALREADY loaded (the public call() loads them before dispatch), so preload for
# the direct Part-2 call; Part 3 hands the raw data URL to adapters.vision(), whose public path loads it itself.
LOADED = adapters._load_image(PNG)
MODEL = "anthropic:claude-opus-4-8"
BLOCK_S = 30.0                                                      # the transport "hangs" this long — far past the deadline
TIMEOUT_S = 1.0                                                     # the wall-clock deadline the daemon-join must enforce


HANG_VISION_READ_FLOOR_S = 60


def main():
    fails = []
    from functools import partial
    from _script_checks import record_script_check
    ck = partial(record_script_check, fails)

    init_kwargs = []                                               # what each fake Anthropic client was constructed with
    stream_entered = threading.Event()

    class _FakeUsage:
        input_tokens = 10
        output_tokens = 5
        cache_creation_input_tokens = 0
        cache_read_input_tokens = 0

    class _FakeBlock:
        type = "text"
        text = "a faithful one-sentence caption of the image"

    class _FakeMessage:
        content = [_FakeBlock()]
        usage = _FakeUsage()
        stop_reason = "end_turn"
        model = "claude-opus-4-8"

    # ── PART 2: a transport that BLOCKS the streamed read until the client is closed (the deadline cancel) or BLOCK_S ──
    class _BlockingStream:
        def __init__(self, closed):
            self._closed = closed

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get_final_message(self):
            stream_entered.set()
            # models a large vision response whose body never completes: it returns only when c.close() fires the event
            # (the real deadline cancel) or BLOCK_S elapses. The join on the main thread is what must cut this at timeout_s.
            if self._closed.wait(BLOCK_S):
                raise RuntimeError("connection closed by client (deadline cancel)")
            return _FakeMessage()

    class _BlockingMessages:
        def __init__(self, closed):
            self._closed = closed

        def stream(self, **kw):
            return _BlockingStream(self._closed)

    class _BlockingAnthropic:
        def __init__(self, **kwargs):
            init_kwargs.append(kwargs)
            self._closed = threading.Event()
            self.messages = _BlockingMessages(self._closed)
            self.closed_flag = {"closed": False}
            _BlockingAnthropic.last = self

        def close(self):
            self.closed_flag["closed"] = True
            self._closed.set()                                     # unblock the daemon read (models the connection teardown)

    print("-- PART 2: a BLOCKING vision transport is cut at the deadline (bounded _CallDeadline), not a hang --")
    init_kwargs.clear()
    anthropic.Anthropic = _BlockingAnthropic
    real_thread = threading.Thread
    join_bounds = []

    class ObservedVisionThread(real_thread):
        def join(self, timeout=None):
            assert stream_entered.wait(scaled_test_hang_guard_seconds())
            join_bounds.append((timeout, stream_entered.is_set(), self.is_alive()))
            return super().join(timeout=0)

    with patch.object(adapters, "threading", SimpleNamespace(**(vars(threading) | {"Thread": ObservedVisionThread}))):
        rv = adapters._call_once(MODEL, "Describe the image.", max_tokens=64, timeout_s=TIMEOUT_S,
                                 images=[LOADED], _skip_lane=True)
    ck("the vision worker receives the caller's finite join bound while its stream is blocked",
       join_bounds == [(TIMEOUT_S, True, True)])
    ck("the blocked stream was entered before cancellation", stream_entered.is_set())
    ck("the outcome is a _CallDeadline (a wall-clock deadline, not a generic transport error)",
       rv.get("error_type") == "_CallDeadline")
    ck("the deadline reason is surfaced whole", "deadline_exceeded" in (rv.get("error") or ""))
    ck("the vision client uses the floored SDK read timeout",
       bool(init_kwargs) and init_kwargs[-1]["timeout"].read == max(TIMEOUT_S, HANG_VISION_READ_FLOOR_S))
    ck("c.close() WAS invoked at the deadline",
       getattr(_BlockingAnthropic, "last", None) is not None and _BlockingAnthropic.last.closed_flag["closed"])

    # ── PART 3: the NAMED vision entry inherits the fix (funnels through call()→_call_once) ──
    caption_ready = threading.Event()
    class _OkStream:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get_final_message(self):
            caption_ready.set()
            return _FakeMessage()

    class _OkMessages:
        def stream(self, **kw):
            return _OkStream()

    class _OkAnthropic:
        def __init__(self, **kwargs):
            init_kwargs.append(kwargs)
            self.messages = _OkMessages()

        def close(self):
            pass

    print("\n-- PART 3: adapters.vision(images=…, timeout_s=…) inherits the floored timeout --")
    init_kwargs.clear()
    anthropic.Anthropic = _BlockingAnthropic
    rvn_blocked = adapters.vision(MODEL, "Describe the image.", [PNG], timeout_s=TIMEOUT_S)
    ck("the named vision deadline cancels its blocked stream", rvn_blocked.get("error_type") == "_CallDeadline")
    ck("the named vision entry has the floored SDK read timeout",
       bool(init_kwargs) and init_kwargs[-1]["timeout"].read == max(TIMEOUT_S, HANG_VISION_READ_FLOOR_S))
    init_kwargs.clear()
    anthropic.Anthropic = _OkAnthropic
    rvn = adapters.vision(MODEL, "Describe the image.", [PNG], timeout_s=TIMEOUT_S)
    ck("the caption stream completed", caption_ready.is_set())
    ck("the named vision entry succeeds (returns a caption)", not rvn.get("error") and bool(rvn.get("text")))
    ck("the named success path retains the caller supplied deadline",
       bool(init_kwargs) and init_kwargs[-1]["timeout"].read == max(TIMEOUT_S, HANG_VISION_READ_FLOOR_S))

    print(f"\n{'[FAIL]' if fails else 'OK'} test_anthropic_vision_hang_bounded: {len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
