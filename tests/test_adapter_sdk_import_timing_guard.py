"""The metered request timer excludes SDK import and exposes its cold-start duration."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-adapter-sdk-import-timing-guard-")
import builtins
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from _private_module_time import private_module_time

from spendguard.generate.execution import adapters
from spendguard import vendor_call

IMPORT_DELAY_S = 7.0
REQUEST_DELAY_S = 2.0
TEST_OUTPUT_TOKENS = 8
TEST_MODEL = "openai:timing-guard-model"
TEST_PROMPT = "timing guard"
TEST_KEY = "test-key"

source_override = os.environ.get("SPENDGUARD_ADAPTER_TIMING_SOURCE")
if source_override:
    source_path = Path(source_override)
    exec(compile(source_path.read_text(), str(source_path), "exec"), adapters.__dict__)

clock = [0.0]
real_import = builtins.__import__


def adapter_timing_fake_completion(**_kwargs):
    clock[0] += REQUEST_DELAY_S
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok"), finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
    )


def adapter_timing_fake_sdk_import(name, *args, **kwargs):
    if name == "openai":
        clock[0] += IMPORT_DELAY_S
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=adapter_timing_fake_completion)))
        return SimpleNamespace(OpenAI=lambda **_options: client)
    return real_import(name, *args, **kwargs)


with (patch("builtins.__import__", side_effect=adapter_timing_fake_sdk_import),
      patch.object(adapters, "time", private_module_time(
          adapters, time=lambda: clock[0], monotonic=lambda: clock[0])),
      patch.object(adapters.config, "api_key", return_value=TEST_KEY),
      patch.object(vendor_call, "served_check", return_value="served")):
    result = adapters._call_once(TEST_MODEL, TEST_PROMPT, max_tokens=TEST_OUTPUT_TOKENS, _skip_lane=True)

assert result.get("error") is None, result
assert result["latency"] == REQUEST_DELAY_S, result
assert result.get("cold_start_s") == IMPORT_DELAY_S, result
print("OK test_adapter_sdk_import_timing_guard: request excludes SDK import; cold start reported")
