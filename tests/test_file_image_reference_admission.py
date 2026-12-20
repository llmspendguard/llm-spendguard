"""Provider file image references are unknown-dimension images, never text."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-file-image-ref-")

from spendguard import content_tokens
from spendguard.manage.admission import gate
from unittest.mock import patch
from contextlib import redirect_stderr
from io import StringIO
import json

FILE_ID = "file-test-image"
REMOTE_IMAGE = "https://example.invalid/image.png"
INLINE_IMAGE = "data:image/png;base64,iVBORw0KGgo="
OPENAI_MODEL = "gpt-4o"
ANTHROPIC_MODEL = "claude-sonnet-4-5"
RESPONSES_ENDPOINT = "/v1/responses"
BUDGET_CAP = 1
IMAGE_FORMS = (
    ("openai", {"type": "input_image", "file_id": FILE_ID}),
    ("anthropic", {"type": "image", "source": {"type": "file", "file_id": FILE_ID}}),
)

def test_provider_image_source_forms_are_media():
    forms = (
        {"type": "image_url", "image_url": {"url": REMOTE_IMAGE}},
        {"type": "image_url", "image_url": {"url": INLINE_IMAGE}},
        {"type": "input_image", "image_url": REMOTE_IMAGE},
        {"type": "input_image", "image_url": INLINE_IMAGE},
        IMAGE_FORMS[0][1],
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}},
        {"type": "image", "source": {"type": "url", "url": REMOTE_IMAGE}},
        IMAGE_FORMS[1][1],
    )
    assert all(content_tokens.has_media(form) for form in forms)
    assert not content_tokens.has_media({"type": "document", "source": {"type": "file", "file_id": FILE_ID}})


def test_image_file_references_are_unruled_with_fallback():
    for provider, image in IMAGE_FORMS:
        assert content_tokens.has_media(image)
        try:
            content_tokens.count_detail(image, provider=provider, model="unknown")
        except content_tokens.ImageTokenRuleMissing as error:
            assert FILE_ID in str(error)
        else:
            raise AssertionError("unknown image dimensions must be unruled")
        count, detail = content_tokens.count_detail(image, provider=provider, model="unknown", allow_unknown_images=True)
        assert count == content_tokens.fallback_image_tokens()
        assert detail["images_fallback"] == 1 and detail["unruled"]
        assert detail["text_tokens"] == 0

def test_file_image_admission_warns_or_refuses():
    for provider, image in IMAGE_FORMS:
        if provider == "openai":
            estimator = gate._est_oai_resp
            request = {"model": OPENAI_MODEL, "input": [{"role": "user", "content": [image]}]}
        else:
            estimator = gate._est_anth_msg
            request = {"model": ANTHROPIC_MODEL, "messages": [{"role": "user", "content": [image]}]}
        with patch.object(gate, "_rt_budget", return_value=float("inf")), \
             patch.object(gate, "_calls_cap_applies", return_value=False), \
             patch.object(gate._call_corpus_accessors, "resolve_calls_current", return_value={}), \
             patch("spendguard.config.class_cap", return_value=None), \
             patch("spendguard.config.daily_cap", return_value=None), \
             patch("spendguard.config.monthly_cap", return_value=None), \
             patch("spendguard.config.scoped_intent_authorizations", return_value=[]):
            output = StringIO()
            with redirect_stderr(output):
                gate._rt_precheck_guard(estimator, request)
            assert FILE_ID in output.getvalue() and "UNRULED" in output.getvalue()
            assert str(content_tokens.fallback_image_tokens()) in output.getvalue()
            with patch.object(gate, "_rt_budget", return_value=BUDGET_CAP), patch.object(gate, "_allow", return_value=True):
                try:
                    gate._rt_precheck_guard(estimator, request)
                except gate.SpendGateRefused as error:
                    assert FILE_ID in str(error)
                else:
                    raise AssertionError("budget-capped file image must be refused")

def test_file_images_follow_batch_admission_policy():
    openai_image = IMAGE_FORMS[0][1]
    anthropic_image = IMAGE_FORMS[1][1]
    body = {"model": OPENAI_MODEL, "input": [{"role": "user", "content": [openai_image]}]}
    row = json.dumps({"url": RESPONSES_ENDPOINT, "body": body}).encode()
    requests = [{"params": {"model": ANTHROPIC_MODEL, "messages": [{"role": "user", "content": [anthropic_image]}]}}]
    calls = ((gate._gate_openai_files, {"purpose": "batch", "file": row}),
             (gate._gate_anthropic, {"requests": requests}))
    with patch.object(gate, "_calls_cap_applies", return_value=False), \
         patch.object(gate._call_corpus_accessors, "resolve_calls_current", return_value={}), \
         patch("spendguard.config.class_cap", return_value=None), \
         patch("spendguard.config.daily_cap", return_value=None), \
         patch("spendguard.config.monthly_cap", return_value=None), \
         patch("spendguard.config.scoped_intent_authorizations", return_value=[]):
        for call, arguments in calls:
            with patch.object(gate, "_cap", return_value=float("inf")):
                output = StringIO()
                with redirect_stderr(output):
                    call(arguments)
                assert FILE_ID in output.getvalue() and "UNRULED" in output.getvalue()
                assert str(content_tokens.fallback_image_tokens()) in output.getvalue()
            with patch.object(gate, "_cap", return_value=BUDGET_CAP), patch.object(gate, "_allow", return_value=True):
                try:
                    call(arguments)
                except gate.SpendGateRefused as error:
                    assert FILE_ID in str(error)
                else:
                    raise AssertionError("budget-capped file image batch must be refused")

if __name__ == "__main__":
    test_file_images_follow_batch_admission_policy()
    test_provider_image_source_forms_are_media()
    test_file_image_admission_warns_or_refuses()
    test_image_file_references_are_unruled_with_fallback()
