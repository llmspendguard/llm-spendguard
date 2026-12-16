"""Gate archive indexing resumes in bounded owner passes."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-gate-backfill-")

import gzip
import json
import tempfile
from pathlib import Path

from spendguard.platform.home_reclaim_scan import maintain_gate_audit_index_batch, read_gate_audit_records


def check_gate_audit_index_backfill_resume():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "gate.jsonl"
        for number in range(3):
            with gzip.open(path.with_name(path.name + f".{number + 1}.gz"), "wt") as stream:
                stream.write(json.dumps({"batch_id": str(number), "ts": str(number)}) + "\n")
        first = maintain_gate_audit_index_batch(path)
        assert first["indexed"] == 1 and not first["complete"]
        try:
            list(read_gate_audit_records(path, batch_id="2"))
        except RuntimeError as error:
            assert "incomplete" in str(error)
        else:
            raise AssertionError("incomplete index returned a possibly wrong answer")
        assert maintain_gate_audit_index_batch(path)["indexed"] == 1
        assert maintain_gate_audit_index_batch(path)["indexed"] == 1
        assert maintain_gate_audit_index_batch(path)["complete"]
        assert list(read_gate_audit_records(path, batch_id="2"))[0]["batch_id"] == "2"


if __name__ == "__main__":
    check_gate_audit_index_backfill_resume()
    print("OK test_gate_audit_index_backfill")
