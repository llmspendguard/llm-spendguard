"""Provider latency must follow elapsed time despite wall-clock changes."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-provider-lane-clock-")

import json
import subprocess
import time
from types import SimpleNamespace

from spendguard import config
from spendguard.generate.execution import (
    adapters, antigravity_exec, codex_exec, grok_exec, kimi_exec, subscription_cli_results, subscription_exec, zai_exec, zcode_exec,
)
from spendguard.manage.token_operations import token_operations_accessors

_PROVIDER_WALL_ORIGIN = 10000.0
_PROVIDER_MONOTONIC_ORIGIN = 100.0
_PROVIDER_CLOCK_STEP_SECONDS = 30.0
_PROVIDER_CLOCK_ZERO_SECONDS = 0.0
_PROVIDER_CLOCK_TOKEN_COUNT = 1
_PROVIDER_CLOCK_PROMPT = "offline clock test"
_PROVIDER_CLOCK_MODEL = "openai:gpt-5.5"
_PROVIDER_CLOCK_BINARY = "offline-provider"
_PROVIDER_CLOCK_RESPONSE = {"status": "SUCCESS", "response": "ok", "usage": {}}
_SUBSCRIPTION_CLOCK_RESPONSE = {"result": "ok", "usage": {
    "input_tokens": _PROVIDER_CLOCK_TOKEN_COUNT, "output_tokens": _PROVIDER_CLOCK_TOKEN_COUNT}}
_KIMI_CLOCK_RESPONSE = {"role": "assistant", "content": "ok"}
_ZAI_CLOCK_RESPONSE = {"content": [{"type": "text", "text": "ok"}], "usage": {}}


class ProviderClockProxy:
    def __init__(self, wall_step, elapsed_step):
        self.wall_step = wall_step
        self.elapsed_step = elapsed_step
        self.finished = False

    def time(self):
        return _PROVIDER_WALL_ORIGIN + (self.wall_step if self.finished else _PROVIDER_CLOCK_ZERO_SECONDS)

    def monotonic(self):
        return _PROVIDER_MONOTONIC_ORIGIN + (self.elapsed_step if self.finished else _PROVIDER_CLOCK_ZERO_SECONDS)

    def __getattr__(self, name):
        return getattr(time, name)


def _run_antigravity_clock_case(monkeypatch, wall_step, elapsed_step):
    clock = ProviderClockProxy(wall_step, elapsed_step)

    def finish_antigravity_process(*args, **kwargs):
        clock.finished = True
        return SimpleNamespace(returncode=0, stdout=json.dumps(_PROVIDER_CLOCK_RESPONSE), stderr="")

    monkeypatch.setattr(antigravity_exec, "time", clock)
    monkeypatch.setattr(subscription_cli_results, "time", clock)
    monkeypatch.setattr(antigravity_exec, "_bin", lambda: _PROVIDER_CLOCK_BINARY)
    monkeypatch.setattr(config, "lane_exec_env", lambda executable: {})
    monkeypatch.setattr(antigravity_exec, "run_owned_lane_subprocess", finish_antigravity_process)
    return antigravity_exec.run_prompt(_PROVIDER_CLOCK_PROMPT)


def test_antigravity_wall_step_does_not_inflate_latency(monkeypatch):
    result = _run_antigravity_clock_case(monkeypatch, _PROVIDER_CLOCK_STEP_SECONDS, _PROVIDER_CLOCK_ZERO_SECONDS)
    assert result["latency"] == _PROVIDER_CLOCK_ZERO_SECONDS, result


def test_antigravity_monotonic_step_appears_in_latency(monkeypatch):
    result = _run_antigravity_clock_case(monkeypatch, _PROVIDER_CLOCK_ZERO_SECONDS, _PROVIDER_CLOCK_STEP_SECONDS)
    assert result["latency"] == _PROVIDER_CLOCK_STEP_SECONDS, result


def _run_cli_provider_clock_case(monkeypatch, module, wall_step, elapsed_step):
    clock = ProviderClockProxy(wall_step, elapsed_step)

    def finish_cli_provider_process(*args, **kwargs):
        clock.finished = True
        output = (json.dumps(_PROVIDER_CLOCK_RESPONSE) if module is zcode_exec else
                  json.dumps(_SUBSCRIPTION_CLOCK_RESPONSE) if module is subscription_exec else
                  json.dumps(_KIMI_CLOCK_RESPONSE) if module is kimi_exec else "ok")
        return SimpleNamespace(returncode=0, stdout=output, stderr="")

    monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(module, "_bin", lambda: _PROVIDER_CLOCK_BINARY)
    monkeypatch.setattr(config, "lane_exec_env", lambda executable: {})
    monkeypatch.setattr(module, "run_owned_lane_subprocess", finish_cli_provider_process)
    if module is subscription_exec:
        return module.run_prompt(_PROVIDER_CLOCK_PROMPT)
    return module.run_prompt(_PROVIDER_CLOCK_PROMPT, agentic=True, cwd=".")


def test_grok_wall_step_does_not_inflate_latency(monkeypatch):
    result = _run_cli_provider_clock_case(monkeypatch, grok_exec, _PROVIDER_CLOCK_STEP_SECONDS, _PROVIDER_CLOCK_ZERO_SECONDS)
    assert result["latency"] == _PROVIDER_CLOCK_ZERO_SECONDS, result


def test_grok_monotonic_step_appears_in_latency(monkeypatch):
    result = _run_cli_provider_clock_case(monkeypatch, grok_exec, _PROVIDER_CLOCK_ZERO_SECONDS, _PROVIDER_CLOCK_STEP_SECONDS)
    assert result["latency"] == _PROVIDER_CLOCK_STEP_SECONDS, result


def test_zcode_wall_step_does_not_inflate_latency(monkeypatch):
    result = _run_cli_provider_clock_case(monkeypatch, zcode_exec, _PROVIDER_CLOCK_STEP_SECONDS, _PROVIDER_CLOCK_ZERO_SECONDS)
    assert result["latency"] == _PROVIDER_CLOCK_ZERO_SECONDS, result


def test_zcode_monotonic_step_appears_in_latency(monkeypatch):
    result = _run_cli_provider_clock_case(monkeypatch, zcode_exec, _PROVIDER_CLOCK_ZERO_SECONDS, _PROVIDER_CLOCK_STEP_SECONDS)
    assert result["latency"] == _PROVIDER_CLOCK_STEP_SECONDS, result


def test_kimi_cold_wall_step_does_not_inflate_latency(monkeypatch):
    result = _run_cli_provider_clock_case(monkeypatch, kimi_exec, _PROVIDER_CLOCK_STEP_SECONDS, _PROVIDER_CLOCK_ZERO_SECONDS)
    assert result["latency"] == _PROVIDER_CLOCK_ZERO_SECONDS, result


def test_kimi_cold_monotonic_step_appears_in_latency(monkeypatch):
    result = _run_cli_provider_clock_case(monkeypatch, kimi_exec, _PROVIDER_CLOCK_ZERO_SECONDS, _PROVIDER_CLOCK_STEP_SECONDS)
    assert result["latency"] == _PROVIDER_CLOCK_STEP_SECONDS, result


def test_subscription_wall_step_does_not_inflate_latency(monkeypatch):
    result = _run_cli_provider_clock_case(monkeypatch, subscription_exec, _PROVIDER_CLOCK_STEP_SECONDS, _PROVIDER_CLOCK_ZERO_SECONDS)
    assert result["latency"] == _PROVIDER_CLOCK_ZERO_SECONDS, result


def test_subscription_monotonic_step_appears_in_latency(monkeypatch):
    result = _run_cli_provider_clock_case(monkeypatch, subscription_exec, _PROVIDER_CLOCK_ZERO_SECONDS, _PROVIDER_CLOCK_STEP_SECONDS)
    assert result["latency"] == _PROVIDER_CLOCK_STEP_SECONDS, result


def _run_adapter_clock_case(monkeypatch, wall_step, elapsed_step):
    import openai
    from spendguard.generate.execution import vendor_call

    clock = ProviderClockProxy(wall_step, elapsed_step)

    def finish_adapter_request(**kwargs):
        clock.finished = True
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=_PROVIDER_CLOCK_PROMPT),
                                                        finish_reason=None)],
                               usage=SimpleNamespace(prompt_tokens=_PROVIDER_CLOCK_TOKEN_COUNT,
                                                     completion_tokens=_PROVIDER_CLOCK_TOKEN_COUNT))

    completions = SimpleNamespace(create=finish_adapter_request)
    monkeypatch.setattr(adapters, "time", clock)
    monkeypatch.setattr(config, "api_key", lambda key: _PROVIDER_CLOCK_PROMPT)
    monkeypatch.setattr(vendor_call, "served_check", lambda *args: "served")
    monkeypatch.setattr(openai, "OpenAI", lambda **kwargs: SimpleNamespace(chat=SimpleNamespace(completions=completions)))
    return adapters._call_once(_PROVIDER_CLOCK_MODEL, _PROVIDER_CLOCK_PROMPT,
                               max_tokens=_PROVIDER_CLOCK_TOKEN_COUNT, _skip_lane=True)


def test_adapter_wall_step_does_not_inflate_latency(monkeypatch):
    result = _run_adapter_clock_case(monkeypatch, _PROVIDER_CLOCK_STEP_SECONDS, _PROVIDER_CLOCK_ZERO_SECONDS)
    assert result["latency"] == _PROVIDER_CLOCK_ZERO_SECONDS, result


def test_adapter_monotonic_step_appears_in_latency(monkeypatch):
    result = _run_adapter_clock_case(monkeypatch, _PROVIDER_CLOCK_ZERO_SECONDS, _PROVIDER_CLOCK_STEP_SECONDS)
    assert result["latency"] == _PROVIDER_CLOCK_STEP_SECONDS, result


_ANTHROPIC_CLOCK_MODEL = "anthropic:claude-sonnet-4-5"


def _run_anthropic_adapter_clock_case(monkeypatch, wall_step, elapsed_step, fail):
    import anthropic
    from spendguard.generate.execution import vendor_call

    clock = ProviderClockProxy(wall_step, elapsed_step)

    class AnthropicClockStream:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get_final_message(self):
            clock.finished = True
            if fail:
                raise RuntimeError(_PROVIDER_CLOCK_PROMPT)
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=_PROVIDER_CLOCK_PROMPT)],
                                   usage=SimpleNamespace(input_tokens=_PROVIDER_CLOCK_TOKEN_COUNT,
                                                         output_tokens=_PROVIDER_CLOCK_TOKEN_COUNT))

    monkeypatch.setattr(adapters, "time", clock)
    monkeypatch.setattr(config, "api_key", lambda key: _PROVIDER_CLOCK_PROMPT)
    monkeypatch.setattr(vendor_call, "served_check", lambda *args: "served")
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kwargs: SimpleNamespace(
        messages=SimpleNamespace(stream=lambda **kwargs: AnthropicClockStream())))
    return adapters._call_once(_ANTHROPIC_CLOCK_MODEL, _PROVIDER_CLOCK_PROMPT,
                               max_tokens=_PROVIDER_CLOCK_TOKEN_COUNT, _skip_lane=True)


def test_anthropic_adapter_wall_step_does_not_inflate_latency(monkeypatch):
    for fail in (False, True):
        result = _run_anthropic_adapter_clock_case(monkeypatch, _PROVIDER_CLOCK_STEP_SECONDS,
                                                   _PROVIDER_CLOCK_ZERO_SECONDS, fail)
        assert bool(result.get("error")) == fail and result["latency"] == _PROVIDER_CLOCK_ZERO_SECONDS, result


def test_anthropic_adapter_monotonic_step_appears_in_latency(monkeypatch):
    for fail in (False, True):
        result = _run_anthropic_adapter_clock_case(monkeypatch, _PROVIDER_CLOCK_ZERO_SECONDS,
                                                   _PROVIDER_CLOCK_STEP_SECONDS, fail)
        assert bool(result.get("error")) == fail and result["latency"] == _PROVIDER_CLOCK_STEP_SECONDS, result


def _run_zai_clock_case(monkeypatch, wall_step, elapsed_step, fail=False):
    clock = ProviderClockProxy(wall_step, elapsed_step)

    class ZaiClockResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            clock.finished = True
            return json.dumps(_ZAI_CLOCK_RESPONSE).encode()

    monkeypatch.setattr(zai_exec, "time", clock)
    monkeypatch.setattr(zai_exec, "_key", lambda: _PROVIDER_CLOCK_PROMPT)
    def finish_zai_request(*args, **kwargs):
        if fail:
            clock.finished = True
            raise OSError(_PROVIDER_CLOCK_PROMPT)
        return ZaiClockResponse()

    monkeypatch.setattr(zai_exec.urllib.request, "urlopen", finish_zai_request)
    return zai_exec.run_prompt(_PROVIDER_CLOCK_PROMPT, max_tokens=_PROVIDER_CLOCK_TOKEN_COUNT)


def test_zai_wall_step_does_not_inflate_latency(monkeypatch):
    result = _run_zai_clock_case(monkeypatch, _PROVIDER_CLOCK_STEP_SECONDS, _PROVIDER_CLOCK_ZERO_SECONDS)
    assert result["latency"] == _PROVIDER_CLOCK_ZERO_SECONDS, result


def test_zai_monotonic_step_appears_in_latency(monkeypatch):
    result = _run_zai_clock_case(monkeypatch, _PROVIDER_CLOCK_ZERO_SECONDS, _PROVIDER_CLOCK_STEP_SECONDS)
    assert result["latency"] == _PROVIDER_CLOCK_STEP_SECONDS, result


def test_zai_error_wall_step_does_not_inflate_latency(monkeypatch):
    result = _run_zai_clock_case(monkeypatch, _PROVIDER_CLOCK_STEP_SECONDS, _PROVIDER_CLOCK_ZERO_SECONDS, True)
    assert result["error"] and result["latency"] == _PROVIDER_CLOCK_ZERO_SECONDS, result


def test_zai_error_monotonic_step_appears_in_latency(monkeypatch):
    result = _run_zai_clock_case(monkeypatch, _PROVIDER_CLOCK_ZERO_SECONDS, _PROVIDER_CLOCK_STEP_SECONDS, True)
    assert result["error"] and result["latency"] == _PROVIDER_CLOCK_STEP_SECONDS, result


def _run_codex_clock_case(monkeypatch, wall_step, elapsed_step, warm, agentic=False):
    clock = ProviderClockProxy(wall_step, elapsed_step)
    monkeypatch.setattr(codex_exec, "time", clock)
    monkeypatch.setattr(codex_exec, "_bin", lambda: _PROVIDER_CLOCK_BINARY)
    monkeypatch.setattr(config, "lane_exec_env", lambda executable: {})

    def finish_codex_warm_request(*args, **kwargs):
        clock.finished = True
        return {"text": "ok"}

    def finish_codex_cold_process(command, *args):
        output_path = command[command.index(codex_exec.CODEX_OUTPUT_LAST_MESSAGE_FLAG) + 1]
        with open(output_path, "w", encoding="utf-8") as output:
            output.write("ok")
        clock.finished = True
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    if warm:
        monkeypatch.setattr(codex_exec, "_daemon_enabled", lambda: True)
        monkeypatch.setattr(token_operations_accessors, "resolve_run_warm", finish_codex_warm_request)
        return codex_exec._run_prompt_in_cwd(_PROVIDER_CLOCK_PROMPT)
    monkeypatch.setattr(codex_exec, "_run_cold_codex_with_reaper", finish_codex_cold_process)
    if agentic:
        return codex_exec._run_agentic_codex_exec_inner(_PROVIDER_CLOCK_PROMPT, cwd=".")
    return codex_exec.run_cold_prompt(_PROVIDER_CLOCK_PROMPT)


def test_codex_cold_wall_step_does_not_inflate_latency(monkeypatch):
    result = _run_codex_clock_case(monkeypatch, _PROVIDER_CLOCK_STEP_SECONDS, _PROVIDER_CLOCK_ZERO_SECONDS, False)
    assert result["latency"] == _PROVIDER_CLOCK_ZERO_SECONDS, result


def test_codex_cold_monotonic_step_appears_in_latency(monkeypatch):
    result = _run_codex_clock_case(monkeypatch, _PROVIDER_CLOCK_ZERO_SECONDS, _PROVIDER_CLOCK_STEP_SECONDS, False)
    assert result["latency"] == _PROVIDER_CLOCK_STEP_SECONDS, result


def test_codex_warm_wall_step_does_not_inflate_latency(monkeypatch):
    result = _run_codex_clock_case(monkeypatch, _PROVIDER_CLOCK_STEP_SECONDS, _PROVIDER_CLOCK_ZERO_SECONDS, True)
    assert result["latency"] == _PROVIDER_CLOCK_ZERO_SECONDS, result


def test_codex_warm_monotonic_step_appears_in_latency(monkeypatch):
    result = _run_codex_clock_case(monkeypatch, _PROVIDER_CLOCK_ZERO_SECONDS, _PROVIDER_CLOCK_STEP_SECONDS, True)
    assert result["latency"] == _PROVIDER_CLOCK_STEP_SECONDS, result


def test_codex_agentic_wall_step_does_not_inflate_latency(monkeypatch):
    result = _run_codex_clock_case(monkeypatch, _PROVIDER_CLOCK_STEP_SECONDS, _PROVIDER_CLOCK_ZERO_SECONDS, False, True)
    assert result["latency"] == _PROVIDER_CLOCK_ZERO_SECONDS, result


def test_codex_agentic_monotonic_step_appears_in_latency(monkeypatch):
    result = _run_codex_clock_case(monkeypatch, _PROVIDER_CLOCK_ZERO_SECONDS, _PROVIDER_CLOCK_STEP_SECONDS, False, True)
    assert result["latency"] == _PROVIDER_CLOCK_STEP_SECONDS, result


def _run_codex_cold_failure_clock_case(monkeypatch, wall_step, elapsed_step, timed_out):
    clock = ProviderClockProxy(wall_step, elapsed_step)

    def fail_codex_cold_process(command, *args):
        clock.finished = True
        if timed_out:
            raise subprocess.TimeoutExpired(command, _PROVIDER_CLOCK_STEP_SECONDS)
        return SimpleNamespace(returncode=_PROVIDER_CLOCK_TOKEN_COUNT, stdout="", stderr=_PROVIDER_CLOCK_PROMPT)

    monkeypatch.setattr(codex_exec, "time", clock)
    monkeypatch.setattr(codex_exec, "_bin", lambda: _PROVIDER_CLOCK_BINARY)
    monkeypatch.setattr(config, "lane_exec_env", lambda executable: {})
    monkeypatch.setattr(codex_exec, "_run_cold_codex_with_reaper", fail_codex_cold_process)
    return codex_exec.run_cold_prompt(_PROVIDER_CLOCK_PROMPT)


def test_codex_cold_failure_wall_step_does_not_inflate_latency(monkeypatch):
    for timed_out in (False, True):
        result = _run_codex_cold_failure_clock_case(monkeypatch, _PROVIDER_CLOCK_STEP_SECONDS,
                                                     _PROVIDER_CLOCK_ZERO_SECONDS, timed_out)
        assert result["timed_out"] == timed_out and result["latency"] == _PROVIDER_CLOCK_ZERO_SECONDS, result


def test_codex_cold_failure_monotonic_step_appears_in_latency(monkeypatch):
    for timed_out in (False, True):
        result = _run_codex_cold_failure_clock_case(monkeypatch, _PROVIDER_CLOCK_ZERO_SECONDS,
                                                     _PROVIDER_CLOCK_STEP_SECONDS, timed_out)
        assert result["timed_out"] == timed_out and result["latency"] == _PROVIDER_CLOCK_STEP_SECONDS, result


def _run_kimi_warm_clock_case(monkeypatch, wall_step, elapsed_step):
    clock = ProviderClockProxy(wall_step, elapsed_step)

    def finish_kimi_warm_request(*args, **kwargs):
        clock.finished = True
        return {"text": "ok"}

    monkeypatch.setattr(subscription_cli_results, "time", clock)
    return subscription_cli_results.kimi_warm_prompt_result(
        _PROVIDER_CLOCK_PROMPT, None, None, None, None, finish_kimi_warm_request, None)


def test_kimi_warm_wall_step_does_not_inflate_latency(monkeypatch):
    result = _run_kimi_warm_clock_case(monkeypatch, _PROVIDER_CLOCK_STEP_SECONDS, _PROVIDER_CLOCK_ZERO_SECONDS)
    assert result["latency"] == _PROVIDER_CLOCK_ZERO_SECONDS, result


def test_kimi_warm_monotonic_step_appears_in_latency(monkeypatch):
    result = _run_kimi_warm_clock_case(monkeypatch, _PROVIDER_CLOCK_ZERO_SECONDS, _PROVIDER_CLOCK_STEP_SECONDS)
    assert result["latency"] == _PROVIDER_CLOCK_STEP_SECONDS, result


if __name__ == "__main__":
    import sys
    from pytest import MonkeyPatch

    provider_clock_cases = (test_anthropic_adapter_wall_step_does_not_inflate_latency,
                            test_anthropic_adapter_monotonic_step_appears_in_latency,
                            test_codex_cold_failure_wall_step_does_not_inflate_latency,
                            test_codex_cold_failure_monotonic_step_appears_in_latency,
                            test_adapter_wall_step_does_not_inflate_latency,
                            test_adapter_monotonic_step_appears_in_latency,
                            test_zai_error_wall_step_does_not_inflate_latency,
                            test_zai_error_monotonic_step_appears_in_latency,
                            test_antigravity_wall_step_does_not_inflate_latency,
                            test_antigravity_monotonic_step_appears_in_latency,
                            test_grok_wall_step_does_not_inflate_latency,
                            test_grok_monotonic_step_appears_in_latency,
                            test_zcode_wall_step_does_not_inflate_latency,
                            test_zcode_monotonic_step_appears_in_latency,
                            test_kimi_cold_wall_step_does_not_inflate_latency,
                            test_kimi_cold_monotonic_step_appears_in_latency,
                            test_subscription_wall_step_does_not_inflate_latency,
                            test_subscription_monotonic_step_appears_in_latency,
                            test_zai_wall_step_does_not_inflate_latency,
                            test_zai_monotonic_step_appears_in_latency,
                            test_codex_cold_wall_step_does_not_inflate_latency,
                            test_codex_cold_monotonic_step_appears_in_latency,
                            test_codex_warm_wall_step_does_not_inflate_latency,
                            test_codex_warm_monotonic_step_appears_in_latency,
                            test_codex_agentic_wall_step_does_not_inflate_latency,
                            test_codex_agentic_monotonic_step_appears_in_latency,
                            test_kimi_warm_wall_step_does_not_inflate_latency,
                            test_kimi_warm_monotonic_step_appears_in_latency)
    for provider_clock_case in provider_clock_cases:
        if len(sys.argv) > 1 and provider_clock_case.__name__ not in sys.argv[1:]:
            continue
        with MonkeyPatch.context() as provider_clock_patch:
            provider_clock_case(provider_clock_patch)
        print(f"PASS {provider_clock_case.__name__}")
