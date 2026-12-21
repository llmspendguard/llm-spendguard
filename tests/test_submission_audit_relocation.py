"""Submission audit records stay distinct and leave the home directory compact."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-submission-audit-relocation-")

import tempfile
from pathlib import Path

from spendguard.generate.execution import submit


def check_submission_audit_relocation():
    assert Path(submit.AUDIT_DIR) == submit._HOME / submit.SUBMISSION_AUDIT_DIRECTORY
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        target = home / submit.SUBMISSION_AUDIT_DIRECTORY
        suffix = submit.SUBMISSION_AUDIT_SUFFIX

        original_dir = submit.AUDIT_DIR
        original_estimate = submit.estimate_submission_jsonl_cost
        submit.AUDIT_DIR = str(target)
        submit.estimate_submission_jsonl_cost = lambda *args, **kwargs: {
            "requests": 1, "mode": "batch", "in_tok": 1, "out_tok": 1,
            "out_basis": "declared", "token_basis": "declared", "cost": 0,
        }
        try:
            request = home / "requests.jsonl"
            request.write_text("")
            submit.guarded_submit(str(request), "example", None, submit=False)
            submit.guarded_submit(str(request), "example", None, submit=False)
        finally:
            submit.AUDIT_DIR = original_dir
            submit.estimate_submission_jsonl_cost = original_estimate
        from spendguard.platform.submission_audit_catalog import lookup_moved_submission_audits
        records = lookup_moved_submission_audits(home, jsonl_name=request.name)
        assert len(records) == 2
        assert not list(target.glob(f"*{suffix}"))
        assert not list(home.glob(f"*{suffix}"))


if __name__ == "__main__":
    check_submission_audit_relocation()
    print("OK test_submission_audit_relocation")
