"""Metered client read timeout bounds worker lifetime after the deadline closes its client."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-metered-read-worker-")

import threading
import types
from unittest.mock import patch

import httpx
import openai
from spendguard import adapters, config, vendor_call

READ_WORKER_DEADLINE_S = 0.25
READ_WORKER_MAX_TOKENS = 100
READ_WORKER_INPUT_TOKENS = 5
READ_WORKER_OUTPUT_TOKENS = 3
READ_WORKER_MODELS = ("openai:gpt-5.5", "zai:glm-5.2")
READ_WORKER_KEY = "fake-test-key"
READ_WORKER_PROMPT = "offline test prompt"
READ_WORKER_TEXT = "offline response"


class MeteredReadTransportDouble:
    """A read ignores close, but observes the timeout passed to the SDK client."""

    def __init__(self, timeout, blocked):
        self.timeout = timeout
        self.blocked = blocked
        self.entry_gate = threading.Event()
        self.entered = threading.Event()
        self.exited = threading.Event()
        self.release = threading.Event()
        self.closed = threading.Event()
        self.read_timeout = None
        self.read_started = threading.Event()

    def create(self, **kwargs):
        self.entry_gate.wait()
        self.entered.set()
        try:
            if self.blocked:
                self.closed.wait()
                self.read_timeout = self.timeout.read
                self.read_started.set()
                self.release.wait(self.timeout.read)
                raise httpx.ReadTimeout("fake transport read timeout")
            return types.SimpleNamespace(
                choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=READ_WORKER_TEXT),
                                               finish_reason="stop")],
                usage=types.SimpleNamespace(prompt_tokens=READ_WORKER_INPUT_TOKENS,
                                            completion_tokens=READ_WORKER_OUTPUT_TOKENS),
            )
        finally:
            self.exited.set()

    def close(self):
        self.closed.set()


def verify_metered_read_worker_lifetime(model, blocked):
    transports = []

    def build_client(**kwargs):
        transport = MeteredReadTransportDouble(kwargs.get("timeout", openai.DEFAULT_TIMEOUT), blocked)
        transports.append(transport)
        return types.SimpleNamespace(chat=types.SimpleNamespace(completions=transport), close=transport.close)

    original_join = threading.Thread.join

    def join_after_transport_entry(worker, timeout=None):
        # The deadline starts only after the simulated request enters the transport.
        transports[0].entry_gate.set()
        transports[0].entered.wait()
        assert timeout == READ_WORKER_DEADLINE_S, (model, timeout)
        original_join(worker, 0 if blocked else None)

    with (patch.object(openai, "OpenAI", side_effect=build_client),
          patch.object(config, "api_key", return_value=READ_WORKER_KEY),
          patch.object(vendor_call, "served_check", return_value="unchecked"),
          patch.object(threading.Thread, "join", join_after_transport_entry)):
        result = adapters._call_once(model, READ_WORKER_PROMPT, max_tokens=READ_WORKER_MAX_TOKENS, timeout_s=READ_WORKER_DEADLINE_S)
        assert len(transports) == 1
        transport = transports[0]
        try:
            assert transport.entered.is_set(), model
            assert transport.timeout.read == READ_WORKER_DEADLINE_S, (model, transport.timeout)
            if blocked:
                assert result.get("error_type") == "_CallDeadline", (model, result)
                assert transport.closed.is_set(), model
                transport.read_started.wait()
                assert transport.read_timeout == READ_WORKER_DEADLINE_S, model
                transport.exited.wait()
            else:
                assert result.get("error") is None and result.get("text") == READ_WORKER_TEXT, (model, result)
                assert result.get("in_tok") == READ_WORKER_INPUT_TOKENS, (model, result)
                assert result.get("out_tok") == READ_WORKER_OUTPUT_TOKENS, (model, result)
                assert not transport.closed.is_set(), model
                assert transport.exited.is_set(), model
        finally:
            transport.closed.set()
            transport.release.set()
            transport.exited.wait()


def test_metered_read_timeout_worker_exit():
    for model in READ_WORKER_MODELS:
        verify_metered_read_worker_lifetime(model, blocked=True)
        verify_metered_read_worker_lifetime(model, blocked=False)


if __name__ == "__main__":
    test_metered_read_timeout_worker_exit()
    print("metered read worker lifetime: OK")
