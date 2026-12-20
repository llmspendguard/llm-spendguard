"""Anthropic streaming helpers enforce the same image admission as messages.create."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-stream-image-admission-")

import base64
import struct
from unittest.mock import patch

from spendguard import content_tokens, gate
from spendguard.manage.admission import billed_ceiling_door

IMAGE_EDGE = 448
RULED_MODEL = "claude-haiku-4-5"
UNRULED_MODEL = "unpublished-image-model"


def stream_image_request(model):
    header = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", IMAGE_EDGE, IMAGE_EDGE)
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                          "data": base64.b64encode(header).decode()}}
    return {"model": model, "max_tokens": 100, "messages": [{"role": "user", "content": [image]}]}


def test_anthropic_stream_image_admission():
    for wrapper in (gate._wrap_stream, gate._wrap_async_stream):
        calls, estimates = [], []
        def provider_stream(_self, *, calls=calls, **kwargs):
            calls.append(kwargs)
            return object()
        wrapped = wrapper(provider_stream, "get_final_message", gate._est_anth_msg, gate._act_anth_msg)
        with patch.object(billed_ceiling_door, "scoped_sdk_stream_reservation", return_value=None), \
             patch.object(billed_ceiling_door, "wrap_billed_stream_manager", side_effect=lambda manager, *_: manager), \
             patch.object(gate, "_autotune"), \
             patch.object(gate, "_rt_precheck", side_effect=lambda *args, estimates=estimates: estimates.append(args)):
            wrapped(None, **stream_image_request(RULED_MODEL))
        expected = content_tokens.image_tokens(IMAGE_EDGE, IMAGE_EDGE, provider="anthropic", model=RULED_MODEL)
        assert len(calls) == 1 and len(estimates) == 1
        assert estimates[0][2] == expected, (estimates, expected)


def test_anthropic_stream_unruled_image_refusal():
    for wrapper in (gate._wrap_stream, gate._wrap_async_stream):
        calls = []
        def provider_stream(_self, *, calls=calls, **kwargs):
            calls.append(kwargs)
            return object()
        wrapped = wrapper(provider_stream, "get_final_message", gate._est_anth_msg, gate._act_anth_msg)
        with patch.object(billed_ceiling_door, "scoped_sdk_stream_reservation", return_value=None), \
             patch.object(gate, "_autotune"), patch.object(gate, "_rt_budget", return_value=1), \
             patch.object(gate, "_allow", return_value=False):
            try:
                wrapped(None, **stream_image_request(UNRULED_MODEL))
            except gate.SpendGateRefused as error:
                assert UNRULED_MODEL in str(error)
            else:
                raise AssertionError("unruled image reached the provider despite a budget")
        assert not calls


def test_anthropic_stream_disabled_skips_admission():
    for wrapper in (gate._wrap_stream, gate._wrap_async_stream):
        calls = []
        def provider_stream(_self, *, calls=calls, **kwargs):
            calls.append(kwargs)
            return object()
        wrapped = wrapper(provider_stream, "get_final_message", gate._est_anth_msg, gate._act_anth_msg)
        with patch.dict("os.environ", {"GATE_DISABLE": "1"}), gate.refuse_metered():
            wrapped(None, **stream_image_request(RULED_MODEL))
        assert len(calls) == 1


if __name__ == "__main__":
    test_anthropic_stream_image_admission()
    test_anthropic_stream_unruled_image_refusal()
    test_anthropic_stream_disabled_skips_admission()
    print("[OK] Anthropic stream image admission")
