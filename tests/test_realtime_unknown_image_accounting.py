"""Unknown image dimensions must never erase accepted realtime calls."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-image-account-")

import json
import tempfile
from pathlib import Path
from unittest.mock import patch
from spendguard.manage.admission import gate

MODEL = "gpt-4o"
IMAGE = {"type": "input_image", "file_id": "file-test-image"}
REQUEST = {"model": MODEL, "input": [IMAGE]}


def test_unknown_image_realtime_marks_unestimated():
    for streaming in (False, True):
        calls = []
        request = dict(REQUEST, stream=streaming)
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "gate.jsonl"
            with patch.object(gate, "LOG", str(log_path)), \
                 patch.object(gate, "_record_rt", side_effect=lambda *a, _calls=calls, **k: _calls.append((a, k))):
                result = iter([object()]) if streaming else object()
                observed = gate._account_failopen(result, MODEL, request, gate._est_oai_resp, lambda _: None, 0, False)
                if streaming:
                    list(observed)
            events = [json.loads(line) for line in log_path.read_text().splitlines()]
        assert len(calls) == 1 and calls[0][0][2:4] == (None, None)
        assert len(events) == 1 and events[0]["decision"] == "unestimated"
        assert IMAGE["file_id"] in events[0]["reason"]


if __name__ == "__main__":
    test_unknown_image_realtime_marks_unestimated()
