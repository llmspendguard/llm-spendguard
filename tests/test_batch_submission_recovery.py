"""Offline recovery and concurrency proofs against real locking and the ledger."""
import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


def exercise_batch_submission_recovery():
    from spendguard.generate.execution import submit
    from spendguard.generate.execution.submission_recovery import submission_content_digest
    from spendguard.manage.admission import admission_accessors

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
                batch = SimpleNamespace(id=f"batch-{len(accepted)}", status="completed", metadata=kwargs["metadata"])
                accepted.append(batch)
                return batch

            def list(self, **kwargs):
                return SimpleNamespace(data=accepted, has_more=False)

        class FakeClient:
            def __init__(self, **kwargs):
                self.files = FakeFiles()
                self.batches = FakeBatches()

        fake_module = SimpleNamespace(OpenAI=FakeClient)
        original_booking = admission_accessors.resolve_record_accepted_batch_estimate
        with patch.dict(sys.modules, {"openai": fake_module}), patch.object(submit, "_api_key", return_value=None), \
             patch("spendguard.config.budget_backend", return_value="sqlite"):
            with patch("spendguard.generate.execution.submission_recovery.record_submission_completion",
                       side_effect=RuntimeError("crash before saving acceptance")), \
                 patch.object(admission_accessors, "resolve_record_accepted_batch_estimate",
                              side_effect=RuntimeError("crash before booking")):
                try:
                    submit.guarded_submit(str(request), "text-embedding-3-small", None, preflight=False, intent="caller intent")
                except RuntimeError as exc:
                    assert str(exc) == "crash before booking"
                else:
                    raise AssertionError("expected simulated crash")
            try:
                submit.guarded_submit(str(request), "text-embedding-3-small", None, preflight=False)
            except RuntimeError as exc:
                assert "REFUSED duplicate submission" in str(exc) and "unresolved" in str(exc)
            else:
                raise AssertionError("duplicate paid submission was permitted")
            with patch.object(admission_accessors, "resolve_record_accepted_batch_estimate", wraps=original_booking):
                client = FakeClient()
                assert submit.lookup_submitted_batch(str(request), client=client) == accepted[0].id
                assert submit.lookup_submitted_batch(digest=submission_content_digest(request), client=client) == accepted[0].id
                records = submit.lookup_all_submitted_batches(str(request), client=client)
                assert records[0]["intent"] == "caller intent" and records[0]["state"] == "accepted"
            from spendguard.manage.admission import budget
            count = budget._ledger_db().execute("SELECT count(*) FROM spend_events WHERE dedup_key = ?",
                                                ("batch:" + accepted[0].id,)).fetchone()[0]
            assert count == 1, count
            concurrent_request = Path(directory) / "concurrent.jsonl"
            concurrent_row = json.loads(request.read_text())
            concurrent_row["body"]["input"] += " concurrent"
            concurrent_request.write_text(json.dumps(concurrent_row) + "\n")
            concurrent_barrier = threading.Barrier(2)
            concurrent_outcomes = []
            def submit_without_override():
                concurrent_barrier.wait()
                try:
                    concurrent_outcomes.append(submit.guarded_submit(
                        str(concurrent_request), "text-embedding-3-small", None, preflight=False))
                except Exception as exc:
                    concurrent_outcomes.append(exc)
            contenders = [threading.Thread(target=submit_without_override) for _ in range(2)]
            for contender in contenders:
                contender.start()
            for contender in contenders:
                contender.join()
            assert sum(isinstance(outcome, str) for outcome in concurrent_outcomes) == 1, concurrent_outcomes
            assert sum("REFUSED duplicate submission" in str(outcome) for outcome in concurrent_outcomes) == 1
            barrier = threading.Barrier(2)
            outcomes = []
            def competing_submit():
                barrier.wait()
                try:
                    outcomes.append(submit.guarded_submit(str(request), "text-embedding-3-small", None,
                                                          preflight=False, allow_duplicate_submission=True))
                except Exception as exc:
                    outcomes.append(exc)
            threads = [threading.Thread(target=competing_submit) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            assert all(isinstance(result, str) for result in outcomes), outcomes
            records = submit.lookup_all_submitted_batches(str(request), client=client)
            assert len(records) == 3 and len({entry["submission_id"] for entry in records}) == 3
            try:
                submit.lookup_submitted_batch(str(request), client=client)
            except RuntimeError as exc:
                assert "ambiguous" in str(exc)
            else:
                raise AssertionError("ambiguous lookup did not refuse")
    print("OK test_batch_submission_recovery")


if __name__ == "__main__":
    if os.environ.get("SPENDGUARD_RECOVERY_TEST_CHILD"):
        exercise_batch_submission_recovery()
    else:
        with tempfile.TemporaryDirectory(prefix="spendguard-recovery-home-") as home:
            environment = {**os.environ, "SPENDGUARD_HOME": home, "SPENDGUARD_RECOVERY_TEST_CHILD": "1"}
            subprocess.run([sys.executable, __file__], env=environment, check=True)
