"""Packed submission audits remain searchable and recoverable."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-moved-audit-index-")

import json
import tempfile
from pathlib import Path
from unittest.mock import patch


def repair_moved_audit_catalog(home):
    from spendguard.platform.submission_audit_catalog import maintain_submission_audit_catalog_batch
    while not maintain_submission_audit_catalog_batch(home)["complete"]:
        pass


def check_moved_gate_audit_lookup():
    from spendguard.platform.home_reclaim_scan import migrate_legacy_submission_audits, lookup_moved_submission_audits
    from spendguard.platform.submission_audit_packing import SUBMISSION_PACK_INDEX
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        audit = home / "unique.gate.json"
        record = {"batch_id": "batch-test", "jsonl": "/project/input.jsonl"}
        audit.write_text(json.dumps(record))
        assert migrate_legacy_submission_audits(home) == 1
        assert lookup_moved_submission_audits(home, batch_id="batch-test") == [record]
        assert lookup_moved_submission_audits(home, jsonl_name="input.jsonl") == [record]
        index = home / "batch-gate-audits" / SUBMISSION_PACK_INDEX
        for damaged in (True, False):
            if damaged:
                index.write_text("broken")
            else:
                index.unlink()
            repair_moved_audit_catalog(home)
            assert lookup_moved_submission_audits(home, batch_id="batch-test") == [record]


def check_unparseable_moved_audit_is_preserved_and_reported():
    import base64
    import gzip
    from spendguard.platform.home_reclaim_scan import migrate_legacy_submission_audits, lookup_moved_submission_audits
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        audit = home / "legacy.gate.json"
        original = b"invalid audit"
        audit.write_bytes(original)
        assert migrate_legacy_submission_audits(home) == 1
        segment = next((home / "batch-gate-audits").glob("segment-*.jsonl.gz"))
        with gzip.open(segment, "rt") as stream:
            assert base64.b64decode(json.loads(stream.readline())["source_b64"]) == original
        try:
            lookup_moved_submission_audits(home, batch_id="unknown")
        except ValueError as error:
            assert "incomplete" in str(error) and audit.name in str(error)
        else:
            raise AssertionError("unindexable audit was silently omitted")


def test_moved_gate_audit_batch_publishes_once_and_recovers_interruption():
    from spendguard.platform import submission_audit_catalog as catalog
    from spendguard.platform import submission_audit_packing as packing
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        for number in range(5):
            (home / f"{number}.gate.json").write_text(json.dumps({"batch_id": str(number)}))
        with patch.object(packing, "publish_verified_gzip_segment", wraps=packing.publish_verified_gzip_segment) as publish:
            assert catalog.migrate_legacy_submission_audits(home) == 5
            assert publish.call_count == 1
        for number in range(5, 8):
            (home / f"{number}.gate.json").write_text(json.dumps({"batch_id": str(number)}))
        with patch.object(packing, "publish_verified_gzip_segment", side_effect=OSError("interrupted")):
            try:
                catalog.migrate_legacy_submission_audits(home)
            except OSError as error:
                assert str(error) == "interrupted"
            else:
                raise AssertionError("interruption was not propagated")
        assert all((home / f"{number}.gate.json").exists() for number in range(5, 8))
        assert catalog.migrate_legacy_submission_audits(home) == 3
        for number in range(8):
            assert len(catalog.lookup_moved_submission_audits(home, batch_id=str(number))) == 1


if __name__ == "__main__":
    check_moved_gate_audit_lookup()
    check_unparseable_moved_audit_is_preserved_and_reported()
    test_moved_gate_audit_batch_publishes_once_and_recovers_interruption()
    print("OK test_moved_gate_audit_lookup")
