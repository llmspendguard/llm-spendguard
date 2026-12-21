"""Provider file image references are unknown-dimension images, never text."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-file-image-ref-")

from spendguard import content_tokens
from spendguard.manage.admission import gate
from unittest.mock import patch
from contextlib import redirect_stderr
from io import StringIO
import json
import base64
import struct
import tempfile
from pathlib import Path
from spendguard.generate.execution import submit

FILE_ID = "file-test-image"
REMOTE_IMAGE = "https://example.invalid/image.png"
INLINE_IMAGE = "data:image/png;base64,iVBORw0KGgo="
OPENAI_MODEL = "gpt-4o"
ANTHROPIC_MODEL = "claude-sonnet-4-5"
UNRULED_MODEL = "unknown"
RESPONSES_ENDPOINT = "/v1/responses"
BUDGET_CAP = 1
IMAGE_DIMENSION = 16
PNG_HEADER = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR"
PNG_IMAGE = base64.b64encode(PNG_HEADER + struct.pack(">II", IMAGE_DIMENSION, IMAGE_DIMENSION)).decode()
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


def test_unruled_image_obeys_refuse_metered():
    request = {"model": OPENAI_MODEL, "input": [IMAGE_FORMS[0][1]]}
    with patch.object(gate, "_rt_budget", return_value=float("inf")), \
         patch.object(gate, "_calls_cap_applies", return_value=False), \
         patch.object(gate._call_corpus_accessors, "resolve_calls_current", return_value={}), \
         patch("spendguard.config.class_cap", return_value=None), \
         patch("spendguard.config.daily_cap", return_value=None), \
         patch("spendguard.config.monthly_cap", return_value=None), \
         patch("spendguard.config.scoped_intent_authorizations", return_value=[]), gate.refuse_metered():
        try:
            gate._rt_precheck_guard(gate._est_oai_resp, request)
        except gate.MeteredCallRefused:
            pass
        else:
            raise AssertionError("unruled image bypassed refuse_metered")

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


def test_uncapped_file_image_batches_account_fallback():
    row = json.dumps({"url": RESPONSES_ENDPOINT, "body": {"model": OPENAI_MODEL,
                     "input": [IMAGE_FORMS[0][1]]}}).encode()
    requests = [{"params": {"model": ANTHROPIC_MODEL,
                 "messages": [{"role": "user", "content": [IMAGE_FORMS[1][1]]}]}}]
    calls = ((gate._gate_openai_files, {"purpose": "batch", "file": row}),
             (gate._gate_anthropic, {"requests": requests}))
    for call, arguments in calls:
        recorded = []
        with patch.object(gate, "_calls_cap_applies", return_value=False), \
             patch.object(gate._call_corpus_accessors, "resolve_calls_current", return_value={}), \
             patch("spendguard.config.class_cap", return_value=None), \
             patch("spendguard.config.daily_cap", return_value=None), \
             patch("spendguard.config.monthly_cap", return_value=None), \
             patch("spendguard.config.scoped_intent_authorizations", return_value=[]), \
             patch.object(gate, "_cap", return_value=float("inf")), \
             patch.object(gate, "_decide_and_account", side_effect=recorded.append):
            with redirect_stderr(StringIO()):
                call(arguments)
        assert len(recorded) == 1 and recorded[0]["in_tok"] >= content_tokens.fallback_image_tokens()
        assert recorded[0]["cost"] > 0


def test_responses_batch_submit_does_not_treat_image_as_embedding():
    body = {"model": OPENAI_MODEL, "input": [IMAGE_FORMS[0][1]]}
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "batch.jsonl"
        path.write_text(json.dumps({"url": RESPONSES_ENDPOINT, "body": body}))
        try:
            submit.estimate_submission_jsonl_cost(path, OPENAI_MODEL)
        except content_tokens.ImageTokenRuleMissing:
            pass
        else:
            raise AssertionError("Responses image must use the image rule, not embeddings counting")


def test_responses_image_only_batch_is_priced_and_capped():
    image = {"type": "input_image", "image_url": "data:image/png;base64," + PNG_IMAGE}
    body = {"model": OPENAI_MODEL, "input": [image]}
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "batch.jsonl"
        path.write_text(json.dumps({"url": RESPONSES_ENDPOINT, "body": body}))
        estimate = submit.estimate_submission_jsonl_cost(path, OPENAI_MODEL)
        assert estimate["in_tok"] > 0 and estimate["cost"] > 0
        try:
            submit.guarded_submit(path, OPENAI_MODEL, cap_dollars=0, submit=False, preflight=False)
        except RuntimeError as error:
            assert "REFUSED" in str(error)
        else:
            raise AssertionError("image cost must reach guarded_submit's cap")


def test_batch_estimators_use_each_request_model():
    for provider, models in (("openai", (OPENAI_MODEL, "gpt-4o-mini")),
                             ("anthropic", (ANTHROPIC_MODEL, "claude-haiku-4-5"))):
        seen = []
        def count(content, provider=None, model=None, _seen=seen):
            _seen.append(model)
            return 1
        def count_detail(content, provider=None, model=None, **kwargs):
            return count(content, provider=provider, model=model), {"images": 0, "pdf_pages": 0}
        if provider == "openai":
            rows = [{"url": "/v1/chat/completions", "body": {"model": model,
                    "messages": [{"content": "image"}], "max_tokens": 2}} for model in models]
            estimate = lambda values: gate._estimate_openai_jsonl(  # noqa: E731
                "\n".join(map(json.dumps, values)).encode(), declared_out=1)
        else:
            rows = [{"params": {"model": model, "messages": [{"content": "image"}],
                                "max_tokens": 2}} for model in models]
            estimate = lambda values: gate._estimate_anthropic_requests(values, declared_out=1)  # noqa: E731
        with patch.object(gate, "_content_tokens", side_effect=count), \
             patch.object(content_tokens, "count_detail", side_effect=count_detail):
            combined = estimate(rows)
            assert seen == list(models), seen
            singles = [estimate([row]) for row in rows]
        assert abs(combined["cost"] - sum(item["cost"] for item in singles)) < 1e-12
        assert abs(combined["worst_case_cost"] - sum(item["worst_case_cost"] for item in singles)) < 1e-12


def test_later_anthropic_image_uses_its_own_unruled_model():
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG_IMAGE}}
    requests = [{"params": {"model": model, "messages": [{"role": "user", "content": [image]}]}}
                for model in (ANTHROPIC_MODEL, UNRULED_MODEL)]
    try:
        gate._estimate_anthropic_requests(requests)
    except content_tokens.ImageTokenRuleMissing:
        pass
    else:
        raise AssertionError("later request's unruled model must not inherit the first image rule")

if __name__ == "__main__":
    test_later_anthropic_image_uses_its_own_unruled_model()
    test_responses_image_only_batch_is_priced_and_capped()
    test_responses_batch_submit_does_not_treat_image_as_embedding()
    test_batch_estimators_use_each_request_model()
    test_uncapped_file_image_batches_account_fallback()
    test_unruled_image_obeys_refuse_metered()
    test_file_images_follow_batch_admission_policy()
    test_provider_image_source_forms_are_media()
    test_file_image_admission_warns_or_refuses()
    test_image_file_references_are_unruled_with_fallback()
