"""Responses batch image inputs use the realtime vision estimator."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-responses-batch-image-")

import base64
import json
import struct

from spendguard.manage.admission import gate
from spendguard import content_tokens

MODEL = "gpt-4o"
RESPONSES_ENDPOINT = "/v1/responses"
LOW_DETAIL_TOKENS = 85

def test_responses_batch_image_input_matches_realtime():
    image = base64.b64encode(b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 512, 512)).decode()
    body = {"model": MODEL, "input": [{"role": "user", "content": [{"type": "input_image", "image_url": "data:image/png;base64," + image, "detail": "low"}]}]}
    row = {"url": RESPONSES_ENDPOINT, "body": body}
    estimate = gate._estimate_openai_jsonl(json.dumps(row).encode())
    assert estimate["in_tok"] == gate._est_oai_resp(body)[1] == LOW_DETAIL_TOKENS
    body["model"] = "unruled-model"
    try:
        gate._estimate_openai_jsonl(json.dumps(row).encode())
    except content_tokens.ImageTokenRuleMissing:
        pass
    else:
        raise AssertionError("an unruled batch image must reach the unruled policy")

if __name__ == "__main__":
    test_responses_batch_image_input_matches_realtime()
