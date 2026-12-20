"""A guarded batch override reaches the real bulk gate and leaves an audit record."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-batch-force-override-")

import json
import os
import tempfile
import types
from unittest.mock import patch

from spendguard import calls, gate, submit
from spendguard.manage.admission import bulkgate


def test_guarded_batch_force_reaches_bulk_gate():
    model = "gpt-5-nano"
    batch_estimate = {"requests": bulkgate.preview_max() + 1, "model": model, "cost": 1.0}
    class Files:
        def create(self, **kwargs):
            gate._bulkgate_check(batch_estimate)
            return types.SimpleNamespace(id="file")
    class Batches:
        def create(self, **kwargs):
            return types.SimpleNamespace(id="batch")
    client = types.SimpleNamespace(files=Files(), batches=Batches())
    with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl") as source:
        source.write(json.dumps({"url": "/v1/chat/completions", "body": {
            "model": model, "messages": [{"role": "user", "content": "hello"}], "max_tokens": 8}}) + "\n")
        source.flush()
        log = os.path.join(os.path.dirname(bulkgate.config.db_path()), "gate_blocks.jsonl")
        with (patch("openai.OpenAI", return_value=client),
              patch.object(bulkgate, "mode", return_value="block"),
              patch.object(bulkgate, "gate_status", return_value={"fresh": False, "estimated": False,
                  "tested": False, "verified": False, "eval_required": False}),
              patch.dict(os.environ, {"GATE_FORCE": "0"})):
            try:
                submit.guarded_submit(source.name, model, None, preflight=False, force=False)
            except bulkgate.GateBlocked:
                pass
            else:
                raise AssertionError("bulk gate did not block without override")
            assert submit.guarded_submit(source.name, model, None, preflight=False, force=True) == "batch"
        with open(log) as records:
            decisions = [json.loads(line)["decision"] for line in records]
        assert "blocked" in decisions and "override" in decisions
        assert not calls.current().get("batch_force")


if __name__ == "__main__":
    test_guarded_batch_force_reaches_bulk_gate()
