"""Moved submission audits remain searchable by their recorded keys."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-moved-audit-index-")

import json
import tempfile
from pathlib import Path
from unittest.mock import patch


def check_moved_gate_audit_lookup():
    from spendguard.platform.home_reclaim_scan import migrate_legacy_submission_audits, lookup_moved_submission_audits

    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        audit = home / "unique.gate.json"
        audit.write_text(json.dumps({"batch_id": "batch-test", "jsonl": "/project/input.jsonl"}))
        assert migrate_legacy_submission_audits(home) == 1
        assert [path.name for path in lookup_moved_submission_audits(home, batch_id="batch-test")] == [audit.name]
        assert [path.name for path in lookup_moved_submission_audits(home, jsonl_name="input.jsonl")] == [audit.name]
        catalog = home / "batch-gate-audits.index.json"
        catalog.write_text("broken")
        assert [path.name for path in lookup_moved_submission_audits(home, batch_id="batch-test")] == [audit.name]
        envelope = json.loads(catalog.read_text())
        envelope["records"] = {}
        catalog.write_text(json.dumps(envelope))
        assert [path.name for path in lookup_moved_submission_audits(home, batch_id="batch-test")] == [audit.name]
        catalog.with_name(catalog.name + ".dirty").touch()
        assert [path.name for path in lookup_moved_submission_audits(home, batch_id="batch-test")] == [audit.name]
        catalog.unlink()
        with patch("spendguard.manage.token_operations.record_background_maintenance_outcome") as status, \
                patch("spendguard.platform.submission_audit_catalog._submission_audit_catalog_record",
                      side_effect=OSError("injected rebuild read failure")):
            try:
                lookup_moved_submission_audits(home, batch_id="batch-test")
            except OSError:
                assert status.call_args.args[0] == "submission_audit_index_rebuild"
                assert isinstance(status.call_args.args[3], OSError)
            else:
                raise AssertionError("invalid audit did not report rebuild failure")


def check_unparseable_moved_audit_is_preserved_and_reported():
    from spendguard.platform.home_reclaim_scan import migrate_legacy_submission_audits, lookup_moved_submission_audits

    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        audit = home / "legacy.gate.json"
        original = b"invalid audit"
        audit.write_bytes(original)
        assert migrate_legacy_submission_audits(home) == 1
        assert (home / "batch-gate-audits" / audit.name).read_bytes() == original
        for rebuild in (False, True):
            if rebuild:
                (home / "batch-gate-audits.index.json").write_text("broken")
            try:
                lookup_moved_submission_audits(home, batch_id="unknown")
            except ValueError as error:
                assert "incomplete" in str(error) and audit.name in str(error)
            else:
                raise AssertionError("unindexable audit was silently omitted")


if __name__ == "__main__":
    check_moved_gate_audit_lookup()
    check_unparseable_moved_audit_is_preserved_and_reported()
    print("OK test_moved_gate_audit_lookup")
