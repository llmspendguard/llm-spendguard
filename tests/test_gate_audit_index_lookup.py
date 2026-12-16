"""Archived gate queries use the segment catalog and rebuild damaged catalogs."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-gate-index-")

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.platform.home_reclaim_scan import (compact_gate_audit_log, maintain_gate_audit_index_batch,
                                                   read_gate_audit_records)


def check_indexed_gate_audit_lookup():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "gate.jsonl"
        for number in range(50):
            path.write_text(json.dumps({"batch_id": str(number), "ts": f"{number:04d}"}) + "\n")
            compact_gate_audit_log(path, max_bytes=1)
            if number == 0:
                import gzip
                with patch.object(gzip, "open", wraps=gzip.open) as opened:
                    assert len(list(read_gate_audit_records(path, batch_id="0"))) == 1
                    assert opened.call_count == 1
        import gzip
        original = gzip.open
        with patch.object(gzip, "open", wraps=original) as opened:
            records = list(read_gate_audit_records(path, batch_id="7"))
        assert [record["batch_id"] for record in records] == ["7"]
        assert opened.call_count == 1
        assert [record["batch_id"] for record in read_gate_audit_records(path, since="0007", until="0007")] == ["7"]
        catalog = path.with_name(path.name + ".index.json")
        catalog.write_text("broken")
        while not maintain_gate_audit_index_batch(path)["complete"]:
            pass
        assert [record["batch_id"] for record in read_gate_audit_records(path, batch_id="7")] == ["7"]
        assert json.loads(catalog.read_text())


if __name__ == "__main__":
    check_indexed_gate_audit_lookup()
    print("OK test_gate_audit_index_lookup")
