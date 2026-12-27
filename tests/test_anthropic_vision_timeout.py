"""Anthropic vision timeouts use the SDK transport and preserve the owner-approved read floor."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-anthropic-vision-timeout-")
import os
import sys
import tempfile
from unittest.mock import patch

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-anthropic-vision-timeout-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
# Offline scripts must supply their OWN fake key: keyless CI has no ANTHROPIC_API_KEY, so without this the metered path
# short-circuits at the "no key" check BEFORE the monkeypatched client is used, and every assertion cascades (the
# green-locally/red-on-keyless-CI trap — the client is faked below + test_runner points a dead proxy at any real call).
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-test-offline")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

import anthropic                                                    # noqa: E402
import httpx                                                        # noqa: E402
from _script_checks import record_script_check  # noqa: E402
from _private_module_time import private_module_time  # noqa: E402

from spendguard import adapters                                     # noqa: E402

# a real, tiny 1x1 PNG data URL — adapters._load_image parses it (reads dims), so the vision path runs for real
PNG = ("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
MODEL = "anthropic:claude-opus-4-8"                                 # a real catalog model, so pricing/context resolve
VISION_TASK_BOUND_S = 120
SHORT_VISION_TASK_BOUND_S = 5
VISION_READ_FLOOR_S = 60


def main():
    fails = []

    init_kwargs = []                                               # local: what each fake Anthropic client was built with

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

    class _FakeStream:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get_final_message(self):
            return _FakeMessage()

    class _FakeMessages:
        def stream(self, **kw):
            return _FakeStream()

    class _FakeAnthropic:
        def __init__(self, **kwargs):
            init_kwargs.append(kwargs)                             # closes over the local list — no module-global mutation
            self.messages = _FakeMessages()

        def close(self):
            pass

    anthropic.Anthropic = _FakeAnthropic                          # monkeypatch the SDK class (test setup, like the other vision tests)

    print("-- a VISION call uses the SDK-native timeout and task-derived read budget --")
    init_kwargs.clear()
    rv = adapters.call(MODEL, "Describe the image.", images=[PNG], timeout_s=VISION_TASK_BOUND_S)
    record_script_check(fails, "vision call did NOT collapse to error/None (returns text)", not rv.get("error") and bool(rv.get("text")))
    record_script_check(fails, "an Anthropic client was constructed", len(init_kwargs) >= 1)
    sdk_timeout_cls = anthropic._base_client.httpx2.Timeout
    vision_timeout = init_kwargs[-1].get("timeout") if init_kwargs else None
    record_script_check(fails, "vision timeout uses the SDK transport type", isinstance(vision_timeout, sdk_timeout_cls))
    record_script_check(fails, "vision timeout is never the foreign httpx type", not isinstance(vision_timeout, httpx.Timeout))
    record_script_check(fails, "vision read timeout follows the task bound", getattr(vision_timeout, "read", None) == VISION_TASK_BOUND_S)

    init_kwargs.clear()
    adapters.call(MODEL, "Describe the image.", images=[PNG], timeout_s=SHORT_VISION_TASK_BOUND_S)
    short_timeout = init_kwargs[-1].get("timeout") if init_kwargs else None
    record_script_check(fails, "short vision read timeout has the owner-approved floor",
                        getattr(short_timeout, "read", None) == VISION_READ_FLOOR_S)

    # A running fan task's remaining cutoff takes precedence over the vision floor.
    import types
    from spendguard.generate.execution import execution_accessors

    init_kwargs.clear()
    task_clock = types.SimpleNamespace(task_admitted_at=0,
                                       execution_deadline=SHORT_VISION_TASK_BOUND_S)
    with patch.object(adapters, "time", private_module_time(adapters, monotonic=lambda: 0)), \
            patch.object(execution_accessors, "time", private_module_time(execution_accessors, monotonic=lambda: 0)):
        token = execution_accessors.bulk_fan_admission_context.set((None, lambda: True, task_clock))
        try:
            adapters.call(MODEL, "Describe the image.", images=[PNG], timeout_s=SHORT_VISION_TASK_BOUND_S)
        finally:
            execution_accessors.bulk_fan_admission_context.reset(token)
        task_timeout = init_kwargs[-1].get("timeout") if init_kwargs else None
        record_script_check(fails, "vision read timeout stays within the task cutoff",
                            getattr(task_timeout, "read", None) == SHORT_VISION_TASK_BOUND_S)

        init_kwargs.clear()
        token = execution_accessors.bulk_fan_admission_context.set((None, lambda: True, task_clock, True))
        try:
            adapters.call(MODEL, "Describe the image.", images=[PNG], timeout_s=SHORT_VISION_TASK_BOUND_S)
        finally:
            execution_accessors.bulk_fan_admission_context.reset(token)
        queue_timeout = init_kwargs[-1].get("timeout") if init_kwargs else None
        record_script_check(fails, "queue vision read timeout stays within the task cutoff",
                            getattr(queue_timeout, "read", None) == SHORT_VISION_TASK_BOUND_S)

    print("\n-- a TEXT call with the same timeout_s: unchanged, still passes the httpx client timeout --")
    init_kwargs.clear()
    rt = adapters.call(MODEL, "Say hello.", timeout_s=VISION_TASK_BOUND_S)
    record_script_check(fails, "text call succeeds", not rt.get("error") and bool(rt.get("text")))
    record_script_check(fails, "the text client still receives `timeout` (fast-connect cancel preserved for text)",
       bool(init_kwargs) and "timeout" in init_kwargs[-1])

    print(f"\n{'[FAIL]' if fails else 'OK'} test_anthropic_vision_timeout: {len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
