"""Offline proof that an accepted batch is recoverable even if its caller crashes."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

def exercise_batch_submission_recovery():
    from spendguard.generate.execution import submit
    from spendguard.store import configuration
    from spendguard.generate.execution.submission_recovery import submission_content_digest

    with tempfile.TemporaryDirectory(prefix="spendguard-submission-recovery-") as directory:
        request = Path(directory) / "requests.jsonl"
        request.write_text(json.dumps({"custom_id": "item", "method": "POST", "url": "/v1/embeddings",
                                       "body": {"model": "text-embedding-3-small", "input": "example"}}) + "\n")
        accepted = []

        class FakeFiles:
            def create(self, **kwargs):
                return SimpleNamespace(id="file-test")

        class FakeBatches:
            def create(self, **kwargs):
                audit = list(Path(os.environ["SPENDGUARD_HOME"]).glob("*.gate.json"))
                before = json.loads(audit[0].read_text())
                assert before["intent_at"] > 0 and before["jsonl"] == str(request)
                assert before["content_sha256"] == kwargs["metadata"]["spendguard_jsonl_sha256"]
                assert before["intent_id"] == kwargs["metadata"]["spendguard_submission_intent"]
                assert "batch_id" not in before
                batch = SimpleNamespace(id="batch-test", status="completed", metadata=kwargs["metadata"])
                accepted.append(batch)
                return batch

            def list(self, **kwargs):
                return SimpleNamespace(data=accepted, has_more=False)

        class FakeClient:
            def __init__(self, **kwargs):
                self.files = FakeFiles()
                self.batches = FakeBatches()

        fake_module = SimpleNamespace(OpenAI=FakeClient)
        original_update = configuration.update_json
        updates = []

        def crash_before_batch_id_recorded(*args, **kwargs):
            updates.append(args)
            if len(updates) > 2:
                raise RuntimeError("crash")
            return original_update(*args, **kwargs)

        with patch.dict(sys.modules, {"openai": fake_module}), patch.object(submit, "_api_key", return_value=None), \
             patch.object(configuration, "update_json", side_effect=crash_before_batch_id_recorded):
            try:
                submit.guarded_submit(str(request), "text-embedding-3-small", None, preflight=False)
            except RuntimeError as exc:
                assert str(exc) == "crash"
            else:
                raise AssertionError("expected crash")
        client = FakeClient()
        assert submit.lookup_submitted_batch(str(request), client=client) == accepted[0].id
        digest = submission_content_digest(request)
        assert submit.lookup_submitted_batch(digest=digest, client=client) == accepted[0].id
        audit = list(Path(os.environ["SPENDGUARD_HOME"]).glob("*.gate.json"))
        record = json.loads(audit[0].read_text())
        assert "batch_id" not in record and record["content_sha256"] == digest and record["intent_at"] > 0
        with patch.dict(sys.modules, {"openai": fake_module}), patch.object(submit, "_api_key", return_value=None):
            submit.guarded_submit(str(request), "text-embedding-3-small", None, preflight=False)
        record = json.loads(audit[0].read_text())
        assert record["batch_id"] == accepted[0].id and record["content_sha256"] == digest
        assert record["submitted_at"] >= record["intent_at"]
        with patch.object(client.batches, "list", side_effect=AssertionError("unnecessary vendor listing")):
            assert submit.lookup_submitted_batch(str(request), client=client) == accepted[0].id
            assert submit.lookup_submitted_batch(digest=digest, client=client) == accepted[0].id
            submit.guarded_submit(str(request), "text-embedding-3-small", None, submit=False)
            assert submit.lookup_submitted_batch(str(request), client=client) == accepted[0].id
    print("OK test_batch_submission_recovery")


if __name__ == "__main__":
    if os.environ.get("SPENDGUARD_RECOVERY_TEST_CHILD"):
        exercise_batch_submission_recovery()
    else:
        with tempfile.TemporaryDirectory(prefix="spendguard-recovery-home-") as home:
            environment = {**os.environ, "SPENDGUARD_HOME": home, "SPENDGUARD_RECOVERY_TEST_CHILD": "1"}
            subprocess.run([sys.executable, __file__], env=environment, check=True)
