"""Check captured transports refuse before send only within the public scope."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-billed-ceiling-transport-containment-")
import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

from spendguard.generate.spend_capture import bedrock_adapter, http_capture
from spendguard.manage.admission import billed_ceiling_scope

TRANSPORT_CEILING = 1


def verify_billed_transport_containment():
    host = next(iter(http_capture.PROVIDER_HOSTS))
    url = f"https://{host}/v1/messages"
    hits = []
    response = {}
    http_request = SimpleNamespace(url=SimpleNamespace(host=host))
    requests_request = SimpleNamespace(url=url)
    client = SimpleNamespace(meta=SimpleNamespace(service_model=SimpleNamespace(service_name="bedrock-runtime")))

    def transport_send(*args, **kwargs):
        hits.append(args)
        return response

    async def transport_async_send(*args, **kwargs):
        return transport_send(*args, **kwargs)

    httpx_send = http_capture._wrap_httpx_send(transport_send, False)
    httpx_async_send = http_capture._wrap_httpx_send(transport_async_send, True)
    requests_send = http_capture._wrap_requests_send(transport_send)
    urllib_open = http_capture._wrap_urllib_open(transport_send)
    bedrock_send = bedrock_adapter._wrap(transport_send)
    transports = [
        ("raw_http_unreserved", lambda: httpx_send(None, http_request)),
        ("raw_http_unreserved", lambda: asyncio.run(httpx_async_send(None, http_request))),
        ("raw_http_unreserved", lambda: requests_send(None, requests_request)),
        ("raw_http_unreserved", lambda: urllib_open(None, url, b"body")),
        ("bedrock_unreserved", lambda: bedrock_send(client, "Converse", {})),
        ("bedrock_unreserved", lambda: bedrock_send(client, "ConverseStream", {})),
    ]
    old_enabled = http_capture._enabled
    old_recorder = bedrock_adapter._bedrock_realtime_recorder
    old_unpriced = bedrock_adapter.record_unpriced_event
    try:
        http_capture._enabled = lambda: False
        bedrock_adapter.set_bedrock_realtime_recorder(lambda *args, **kwargs: None)
        bedrock_adapter.record_unpriced_event = lambda *args, **kwargs: None
        for reason, send in transports:
            with billed_ceiling_scope.billed_request_ceiling(TRANSPORT_CEILING) as scope:
                try:
                    send()
                except billed_ceiling_scope.UnboundedBilledRequestRefused as exc:
                    assert exc.reason == reason
                else:
                    raise AssertionError(f"{reason} reached the transport")
                assert scope.billed_ceiling_snapshot()["refused"] == 1
            assert not hits
            assert send() is response
            assert len(hits) == 1
            hits.clear()
    finally:
        http_capture._enabled = old_enabled
        bedrock_adapter.set_bedrock_realtime_recorder(old_recorder)
        bedrock_adapter.record_unpriced_event = old_unpriced


def verify_installed_http_transport_scope():
    import httpx

    host = next(iter(http_capture.PROVIDER_HOSTS))
    sends = []
    transport = httpx.MockTransport(lambda request: (sends.append(request), httpx.Response(200))[1])
    with httpx.Client(transport=transport) as client:
        with billed_ceiling_scope.billed_request_ceiling(TRANSPORT_CEILING):
            try:
                client.post(f"https://{host}/", content=b"payload")
            except billed_ceiling_scope.UnboundedBilledRequestRefused as error:
                assert error.reason == "raw_http_unreserved"
            else:
                raise AssertionError("installed httpx hook did not refuse")
            assert not sends
        assert client.post(f"https://{host}/", content=b"payload").status_code == 200
        assert len(sends) == 1


def verify_disabled_gate_scope_refusal():
    try:
        with billed_ceiling_scope.billed_request_ceiling(TRANSPORT_CEILING):
            raise AssertionError("unarmed gate opened")
    except billed_ceiling_scope.UnboundedBilledRequestRefused as error:
        assert error.reason == "gate_unarmed"


def verify_late_bedrock_transport_scope():
    with tempfile.TemporaryDirectory() as directory:
        package = Path(directory) / "botocore"
        package.mkdir()
        (package / "__init__.py").write_text("")
        (package / "client.py").write_text(
            "class BaseClient:\n"
            "    def _make_api_call(self, operation_name, api_params):\n"
            "        self.sends.append(operation_name)\n"
            "        return api_params\n"
        )
        sys.path.insert(0, directory)
        with billed_ceiling_scope.billed_request_ceiling(TRANSPORT_CEILING):
            from botocore.client import BaseClient
            client = BaseClient()
            client.meta = SimpleNamespace(service_model=SimpleNamespace(service_name="bedrock-runtime"))
            client.sends = []
            try:
                client._make_api_call("Converse", {})
            except billed_ceiling_scope.UnboundedBilledRequestRefused as error:
                assert error.reason == "bedrock_unreserved"
            else:
                raise AssertionError("late Bedrock hook did not refuse")
            assert not client.sends
        assert client._make_api_call("Converse", {}) == {}
        assert client.sends == ["Converse"]


def verify_fresh_process_transport_hooks():
    environment = os.environ.copy()
    environment["SPENDGUARD_HTTP_CAPTURE"] = "off"
    subprocess.run([sys.executable, __file__, "installed"], env=environment, check=True)
    subprocess.run([sys.executable, __file__, "late_bedrock"], env=environment, check=True)
    environment["GATE_DISABLE"] = "1"
    environment["SPENDGUARD_NO_AUTOINSTALL"] = "1"
    subprocess.run([sys.executable, __file__, "disabled"], env=environment, check=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["installed"]:
        verify_installed_http_transport_scope()
    elif sys.argv[1:] == ["disabled"]:
        verify_disabled_gate_scope_refusal()
    elif sys.argv[1:] == ["late_bedrock"]:
        verify_late_bedrock_transport_scope()
    else:
        verify_billed_transport_containment()
        verify_fresh_process_transport_hooks()
        print("billed ceiling transport containment: PASS")
