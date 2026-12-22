"""Direct Z.ai HTTP calls honor lane admission and do not replay partial work."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-zai-direct-governor-")
import io
import json
import http.client
import urllib.error
from unittest.mock import patch
import time

from spendguard import dispatch, execution_journal, models
from spendguard.generate.execution import zai_exec


def test_direct_zai_http_runs_under_dispatch_admission():
    admissions = []
    acquire_lane = dispatch.acquire_explicit_lane
    release_lane = dispatch.release_explicit_lane

    def acquire(*args, **kwargs):
        result = acquire_lane(*args, **kwargs)
        admissions.append(("acquired", dispatch.holding()))
        return result

    def release(*args, **kwargs):
        admissions.append(("releasing", dispatch.holding()))
        return release_lane(*args, **kwargs)

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"content":[{"type":"text","text":"ok"}]}'

    def send(*args, **kwargs):
        admissions.append(("send", True))
        return Response()

    with (patch.object(zai_exec, "_key", return_value="fixture"),
          patch.object(dispatch, "acquire_explicit_lane", side_effect=acquire),
          patch.object(dispatch, "release_explicit_lane", side_effect=release),
          patch.object(zai_exec, "_open_zai_url", side_effect=send)):
        assert zai_exec.run_prompt("fixture", max_tokens=1)["text"] == "ok"
    assert admissions == [("acquired", True), ("send", True), ("releasing", True)]
    assert not dispatch.holding()


def test_direct_zai_partial_rate_limit_is_never_replayed():
    body = {"error": {"code": 1302}, "usage": {"output_tokens": 1}, "content": [{"text": "partial"}]}

    def send(*args, **kwargs):
        raise urllib.error.HTTPError("fixture", 429, "limited", {}, io.BytesIO(json.dumps(body).encode()))

    with (patch.object(zai_exec, "_key", return_value="fixture"),
          patch.object(models, "thinking_budget", return_value=1),
          patch.object(zai_exec, "_open_zai_url", side_effect=send) as provider):
        result = zai_exec.run_prompt("fixture", max_tokens=2, reasoning="high")
    assert provider.call_count == 1
    assert result["usage"] == body["usage"] and result["partial_body"]


def test_direct_zai_partial_response_never_retries_thinking_request():
    class PartialResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            raise http.client.IncompleteRead(b"partial", 1)

    with (patch.object(zai_exec, "_key", return_value="fixture"),
          patch.object(models, "thinking_budget", return_value=1),
          patch.object(zai_exec, "_open_zai_url", return_value=PartialResponse()) as provider):
        result = zai_exec.run_prompt("fixture", max_tokens=2, reasoning="high")
    assert provider.call_count == 1
    assert result["completion_bytes"] == b"partial"


def test_direct_zai_preparation_counts_against_deadline():
    timeout = 0.1

    def delayed_key():
        time.sleep(timeout * 2)
        return "fixture"

    with (patch.object(zai_exec, "_key", side_effect=delayed_key),
          patch.object(zai_exec, "_open_zai_url") as provider):
        result = zai_exec.run_prompt("fixture", max_tokens=1, timeout=timeout)
    assert result["timed_out"]
    provider.assert_not_called()


def test_direct_zai_incomplete_error_body_does_not_replay():
    class PartialErrorBody(io.BytesIO):
        def read(self, *args):
            raise http.client.IncompleteRead(b"partial", 1)

    def send(*args, **kwargs):
        raise urllib.error.HTTPError("fixture", 429, "limited", {}, PartialErrorBody())

    with (patch.object(zai_exec, "_key", return_value="fixture"),
          patch.object(models, "thinking_budget", return_value=1),
          patch.object(zai_exec, "_open_zai_url", side_effect=send) as provider):
        result = zai_exec.run_prompt("fixture", max_tokens=2, reasoning="high")
    assert provider.call_count == 1
    assert result["completion_bytes"] == b"partial"


def test_direct_zai_chunk_then_timeout_does_not_replay():
    class InterruptedResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size):
            if not hasattr(self, "sent"):
                self.sent = True
                return b"partial"
            raise TimeoutError("response interrupted")

    with (patch.object(zai_exec, "_key", return_value="fixture"),
          patch.object(models, "thinking_budget", return_value=1),
          patch.object(execution_journal, "current_durable_execution_id", return_value="fixture"),
          patch.object(execution_journal, "append_durable_execution_evidence"),
          patch.object(zai_exec, "_open_zai_url", return_value=InterruptedResponse()) as provider):
        result = zai_exec.run_prompt("fixture", max_tokens=2, reasoning="high")
    assert provider.call_count == 1
    assert result["completion_bytes"] == b"partial"


if __name__ == "__main__":
    failures = []
    for case in (test_direct_zai_http_runs_under_dispatch_admission,
                 test_direct_zai_partial_rate_limit_is_never_replayed,
                 test_direct_zai_partial_response_never_retries_thinking_request,
                 test_direct_zai_preparation_counts_against_deadline,
                 test_direct_zai_incomplete_error_body_does_not_replay,
                 test_direct_zai_chunk_then_timeout_does_not_replay):
        try:
            case()
        except AssertionError:
            failures.append(case.__name__)
    assert not failures, failures
    print("PASS")
