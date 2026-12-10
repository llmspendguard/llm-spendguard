"""Offline recovery and concurrency proofs against real locking and the ledger."""
import json
import multiprocessing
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
        audit_directory = Path(directory) / "estimate-audits"
        paths = [Path(directory) / name / "requests.jsonl" for name in ("first", "second")]
        for path in paths:
            path.parent.mkdir()
            path.write_text(json.dumps({"body": {"model": "text-embedding-3-small", "input": "example"}}) + "\n")
        with patch.object(submit, "AUDIT_DIR", str(audit_directory)):
            for path in paths:
                assert submit.guarded_submit(str(path), "text-embedding-3-small", None, endpoint=submit.EMBEDDING_BATCH_ENDPOINT, submit=False) is None
        audits = list(audit_directory.glob("*.gate.json"))
        assert len(audits) == len(paths), audits
        assert {json.loads(path.read_text())["jsonl"] for path in audits} == {str(path) for path in paths}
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

            def retrieve(self, batch_id):
                return next(batch for batch in accepted if batch.id == batch_id)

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
                    submit.guarded_submit(str(request), "text-embedding-3-small", None, endpoint=submit.EMBEDDING_BATCH_ENDPOINT, preflight=False, intent="caller intent")
                except RuntimeError as exc:
                    assert str(exc) == "crash before booking"
                else:
                    raise AssertionError("expected simulated crash")
            from spendguard.generate.execution import submission_snapshot
            snapshots = []
            original_snapshot = submission_snapshot.snapshot_submission_content
            def track_snapshot(*args):
                result = original_snapshot(*args)
                snapshots.append(result[0])
                return result
            with patch.object(submission_snapshot, "snapshot_submission_content", side_effect=track_snapshot):
                try:
                    submit.guarded_submit(str(request), "text-embedding-3-small", None, endpoint=submit.EMBEDDING_BATCH_ENDPOINT, preflight=False)
                except RuntimeError as exc:
                    assert "REFUSED duplicate submission" in str(exc) and "unresolved" in str(exc)
                else:
                    raise AssertionError("duplicate paid submission was permitted")
            assert snapshots and snapshots[0].closed, "refused reservation leaked the upload snapshot"
            with patch.object(admission_accessors, "resolve_record_accepted_batch_estimate", wraps=original_booking):
                client = FakeClient()
                assert submit.lookup_submitted_batch(str(request), client=client) == accepted[0].id
                assert submit.lookup_submitted_batch(digest=submission_content_digest(request), client=client) == accepted[0].id
                identical_path = Path(directory) / "identical.jsonl"
                identical_path.write_bytes(request.read_bytes())
                assert submit.lookup_submitted_batch(str(identical_path), client=client) == accepted[0].id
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
                        str(concurrent_request), "text-embedding-3-small", None, endpoint=submit.EMBEDDING_BATCH_ENDPOINT, preflight=False))
                except Exception as exc:
                    concurrent_outcomes.append(exc)
            contenders = [threading.Thread(target=submit_without_override) for _ in range(2)]
            for contender in contenders:
                contender.start()
            for contender in contenders:
                contender.join()
            assert sum(isinstance(outcome, str) for outcome in concurrent_outcomes) == 1, concurrent_outcomes
            assert sum("REFUSED duplicate submission" in str(outcome) for outcome in concurrent_outcomes) == 1
            # Separate processes share the filesystem reservation, including the paid preflight.
            process_request = Path(directory) / "process.jsonl"
            process_row = json.loads(request.read_text())
            process_row["body"]["input"] += " process"
            process_request.write_text(json.dumps(process_row) + "\n")
            context = multiprocessing.get_context("fork")
            start = context.Barrier(2)
            calls = context.Queue()
            results = context.Queue()
            def process_contender():
                def fake_preflight(*args, **kwargs):
                    calls.put((os.getpid(), "preflight"))
                    return {"ok": True}
                def fake_upload(*args, **kwargs):
                    calls.put((os.getpid(), "upload"))
                    return SimpleNamespace(id="file-process")
                def fake_create(*args, **kwargs):
                    calls.put((os.getpid(), "batch-create"))
                    return SimpleNamespace(id="batch-process")
                start.wait()
                try:
                    with patch.object(submit, "_preflight_first_request", side_effect=fake_preflight), \
                         patch.object(FakeFiles, "create", side_effect=fake_upload), \
                         patch.object(FakeBatches, "create", side_effect=fake_create), \
                         patch.object(admission_accessors, "resolve_record_accepted_batch_estimate"):
                        submit.guarded_submit(str(process_request), "text-embedding-3-small", None, endpoint=submit.EMBEDDING_BATCH_ENDPOINT, preflight=True)
                    results.put((os.getpid(), "accepted"))
                except Exception as exc:
                    results.put((os.getpid(), str(exc)))
            processes = [context.Process(target=process_contender) for _ in range(2)]
            for process in processes:
                process.start()
            for process in processes:
                process.join()
                assert process.exitcode == 0
            process_results = [results.get() for _ in processes]
            loser = next(pid for pid, outcome in process_results if "REFUSED duplicate submission" in outcome)
            assert sum(outcome == "accepted" for _, outcome in process_results) == 1, process_results
            vendor_calls = []
            while not calls.empty():
                vendor_calls.append(calls.get())
            assert len(vendor_calls) == 3 and all(pid != loser for pid, _ in vendor_calls), vendor_calls

            mutated_request = Path(directory) / "mutated.jsonl"
            mutated_row = json.loads(request.read_text())
            mutated_row["body"]["input"] += " mutated"
            mutated_request.write_text(json.dumps(mutated_row) + "\n")
            original_request = mutated_request.read_text()
            def mutate_during_preflight(*args, **kwargs):
                mutated_request.write_text(mutated_request.read_text() + " ")
                return {"ok": True}
            with patch.object(submit, "_preflight_first_request", side_effect=mutate_during_preflight), \
                 patch.object(FakeFiles, "create") as upload:
                try:
                    submit.guarded_submit(str(mutated_request), "text-embedding-3-small", None, endpoint=submit.EMBEDDING_BATCH_ENDPOINT, preflight=True)
                except RuntimeError as exc:
                    assert "request file changed" in str(exc), exc
                else:
                    raise AssertionError("mutated input was submitted")
                upload.assert_not_called()
            # The preflight failure happened before create, so retrying the same
            # content must not remain blocked by the abandoned reservation.
            mutated_request.write_text(original_request)
            assert submit.guarded_submit(str(mutated_request), "text-embedding-3-small", None,
                                         endpoint=submit.EMBEDDING_BATCH_ENDPOINT, preflight=False)

            # A vendor-confirmed empty terminal batch is safe to replace, including
            # when the second purchase has a different attribution intent.
            terminal_request = Path(directory) / "terminal.jsonl"
            terminal_row = json.loads(request.read_text())
            terminal_row["body"]["input"] += " terminal"
            terminal_request.write_text(json.dumps(terminal_row) + "\n")
            terminal_id = submit.guarded_submit(str(terminal_request), "text-embedding-3-small", None, endpoint=submit.EMBEDDING_BATCH_ENDPOINT,
                                                preflight=False, intent="first intent")
            terminal_batch = next(batch for batch in accepted if batch.id == terminal_id)
            terminal_batch.status = "failed"
            terminal_batch.request_counts = SimpleNamespace(completed=0)
            terminal_batch.output_file_id = None
            terminal_batch.error_file_id = None
            replacement = submit.guarded_submit(str(terminal_request), "text-embedding-3-small", None, endpoint=submit.EMBEDDING_BATCH_ENDPOINT,
                                                preflight=False, intent="second intent")
            assert replacement != terminal_id
            try:
                submit.guarded_submit(str(terminal_request), "text-embedding-3-small", None, endpoint=submit.EMBEDDING_BATCH_ENDPOINT,
                                      preflight=False, intent="third intent")
            except RuntimeError as exc:
                assert replacement in str(exc) or "duplicate submission" in str(exc)
            else:
                raise AssertionError("different intent allowed a duplicate purchase")

            # A child exits after durable reservation but before any batch create.
            from spendguard.generate.execution.submission_recovery import (
                prepare_submission_audit, resolve_abandoned_submission, submission_audit_path,
            )
            abandoned_request = Path(directory) / "abandoned.jsonl"
            abandoned_row = json.loads(request.read_text())
            abandoned_row["body"]["input"] += " abandoned"
            abandoned_request.write_text(json.dumps(abandoned_row) + "\n")
            def abandon_reservation():
                prepare_submission_audit(str(abandoned_request), submit.AUDIT_DIR, {}, None, None, {})
            process = context.Process(target=abandon_reservation)
            process.start()
            process.join()
            assert process.exitcode == 0
            abandoned_path = submission_audit_path(submission_content_digest(abandoned_request), submit.AUDIT_DIR)
            with open(abandoned_path) as handle:
                abandoned_id = next(iter(json.load(handle)["submissions"]))
            proof = resolve_abandoned_submission(abandoned_path, abandoned_id, client=client)
            assert "batch create never began" in proof and "vendor has no matching batch" in proof
            assert submit.guarded_submit(str(abandoned_request), "text-embedding-3-small", None, endpoint=submit.EMBEDDING_BATCH_ENDPOINT, preflight=False)
            barrier = threading.Barrier(2)
            outcomes = []
            def competing_submit():
                barrier.wait()
                try:
                    outcomes.append(submit.guarded_submit(str(request), "text-embedding-3-small", None, endpoint=submit.EMBEDDING_BATCH_ENDPOINT,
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
    # An incomplete provider page is not proof of absence.
    from spendguard.store.call_corpus.callio import find_live_batch_by_metadata
    for data in ([], [SimpleNamespace(id=None, metadata={})]):
        page = SimpleNamespace(data=data, has_more=True)
        client = SimpleNamespace(batches=SimpleNamespace(list=lambda page=page, **kwargs: page))
        try:
            find_live_batch_by_metadata("intent", "unique", client=client, require_complete=True)
        except RuntimeError as exc:
            assert "cannot continue" in str(exc)
        else:
            raise AssertionError("incomplete vendor page was treated as exhaustive")
    print("OK test_batch_submission_recovery")


if __name__ == "__main__":
    if os.environ.get("SPENDGUARD_RECOVERY_TEST_CHILD"):
        exercise_batch_submission_recovery()
    else:
        with tempfile.TemporaryDirectory(prefix="spendguard-recovery-home-") as home:
            environment = {**os.environ, "SPENDGUARD_HOME": home, "SPENDGUARD_RECOVERY_TEST_CHILD": "1"}
            subprocess.run([sys.executable, __file__], env=environment, check=True)
