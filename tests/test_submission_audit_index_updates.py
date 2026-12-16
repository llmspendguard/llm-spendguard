"""New submission audit writes update the searchable catalog."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-submission-audit-index-")

import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


def check_submission_audit_index_updates():
    from spendguard.generate.execution import submit
    from spendguard.platform.home_reclaim_scan import lookup_moved_submission_audits
    from spendguard.platform.submission_audit_catalog import maintain_submission_audit_catalog_batch
    from spendguard.manage.admission import admission_accessors
    import openai

    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        source = home / "input.jsonl"
        source.write_text('{}\n')
        assert maintain_submission_audit_catalog_batch(home)["complete"]
        estimate = {"requests": 1, "cost": 0, "model": "example", "mode": "batch",
                    "in_tok": 0, "out_tok": 0, "out_basis": "measured", "token_basis": "measured"}
        batch = SimpleNamespace(id="batch-example")
        def accept_batch(**_kwargs):
            estimates = lookup_moved_submission_audits(home, jsonl_name=source.name)
            assert len(estimates) == 1 and "batch_id" not in estimates[0]
            assert lookup_moved_submission_audits(home, batch_id=batch.id) == []
            return batch

        client = SimpleNamespace(files=SimpleNamespace(create=lambda **_kw: SimpleNamespace(id="file-example")),
                                 batches=SimpleNamespace(create=accept_batch))
        with (patch.object(submit, "AUDIT_DIR", str(home / submit.SUBMISSION_AUDIT_DIRECTORY)),
              patch.object(submit, "estimate_submission_jsonl_cost", return_value=estimate),
              patch.object(openai, "OpenAI", return_value=client),
              patch.object(submit, "_api_key", return_value="key"),
              patch.object(admission_accessors, "resolve_record_accepted_batch_estimate")):
            assert submit.guarded_submit(str(source), "example", cap_dollars=1, preflight=False) == batch.id
        paths = lookup_moved_submission_audits(home, batch_id=batch.id)
        assert len(paths) == 1 and paths[0]["batch_id"] == batch.id
        assert lookup_moved_submission_audits(home, jsonl_name=source.name) == paths


if __name__ == "__main__":
    check_submission_audit_index_updates()
    print("OK test_submission_audit_index_updates")
